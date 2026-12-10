"""Supplier verification for stage calls and independent bounded receipt reads."""

import asyncio
import hashlib
import json
from datetime import UTC, datetime

import httpx
from cryptography.fernet import InvalidToken
from psycopg.rows import dict_row

from core.errors import ApprovalError
from core.graph.approval_service import ApprovalService, digest
from core.graph.contracts import Ref
from core.graph.stages import verify_runtime
from core.policy.opa_client import PolicyContext, PolicyQuery, PolicyResource
from core.procurement.revisions import approval_amount
from core.tools.grant import GrantError, arguments_digest
from core.tools.payload import ConstrainedExecutionGrant, PlanCipher
from core.tools.provider_auth import _CurrentPolicy, _ReadConnection


def _local_http_client():
    return httpx.Client(trust_env=False)


def approvals_for(settings, policy):
    from apps.api.auth import subject_from_credential

    return ApprovalService(
        settings.database_url,
        policy,
        cipher=PlanCipher(settings.execution_encryption_key.get_secret_value()),
        approvers_provider=lambda: [
            subject_from_credential(item).model_dump(mode="json")
            for item in settings.auth_credentials
        ],
    )


def commit_guard(settings, subject, call, operation):
    """Recheck money authorization under the supplier transaction, serialized with publication."""
    if call.plan_version != 2 or not operation.startswith("money."):
        return None

    def guard(conn):
        from apps.mockcorp.domain import BusinessError

        from core.procurement.policy import current_threshold

        try:
            conn.execute(
                "SELECT pg_advisory_xact_lock_shared(hashtextextended(%s,0))",
                ("procurement-threshold:" + subject.tenant,),
            )
            # Cancellation and approval revocation cannot interleave with this commit.
            conn.execute(
                "SELECT id FROM approval_requests WHERE id=%s FOR SHARE", (call.request_id,)
            )
            conn.execute(
                "SELECT gate_id FROM approval_gates WHERE request_id=%s FOR SHARE",
                (call.request_id,),
            )
            with conn.cursor(row_factory=dict_row) as cursor, _local_http_client() as client:
                row, gate, grant, step, entry, _expected, _key = load(
                    cursor, settings, subject, call
                )
                if not row["snapshot"].get("procurement"):
                    return
                conn.execute(
                    "SELECT id FROM org_members WHERE tenant=%s FOR SHARE", (subject.tenant,)
                )
                threshold, _version = asyncio.run(
                    current_threshold(_ReadConnection(conn), subject.tenant)
                )
                cursor.execute(
                    "SELECT gate_id FROM approval_gates WHERE request_id=%s AND gate_id='finance'",
                    (row["id"],),
                )
                finance = cursor.fetchone()
                if (
                    finance or approval_amount(row["snapshot"]["procurement"]) >= threshold
                ) and gate["gate_id"] != "finance":
                    raise GrantError(403, "procurement_current_rule_finance_required")
                policy = _CurrentPolicy(settings, client)
                if operation == "money.create_order" and entry.get("status") != "succeeded":
                    from core.procurement.constraints import reasons

                    context = row["snapshot"]["procurement"]
                    quoted = next(
                        (
                            q
                            for index, q in enumerate(context["quotes"], 1)
                            if q.get("step_id", f"order_{index}") == step.id
                        ),
                        None,
                    )
                    if quoted is None:
                        raise GrantError(403, "procurement_plan_quote_binding_changed")
                    reviews = asyncio.run(
                        reasons(
                            _ReadConnection(conn),
                            row["tenant"],
                            context["department_id"],
                            [quoted],
                        )
                    )
                    if set(reviews) - set(context.get("review_reasons", [])):
                        raise GrantError(
                            409, "procurement_current_team_rule_requires_new_business_confirmation"
                        )
                asyncio.run(
                    verify_runtime(
                        approvals_for(settings, policy),
                        _ReadConnection(conn),
                        row,
                        gate,
                        grant,
                        supplier_validation=True,
                    )
                )
                if row["snapshot"]["procurement"].get("refund"):
                    from core.procurement.refunds import verify as verify_refund

                    asyncio.run(verify_refund(_ReadConnection(conn), row))
        except (GrantError, ApprovalError) as exc:
            raise BusinessError(exc.status, exc.detail) from exc

    return guard


def load(cursor, settings, subject, call):
    cursor.execute(
        "SELECT * FROM approval_requests WHERE id=%s AND tenant=%s",
        (call.request_id, subject.tenant),
    )
    row = cursor.fetchone()
    cursor.execute(
        "SELECT * FROM approval_gates WHERE request_id=%s AND gate_id=%s AND tenant=%s",
        (call.request_id, call.gate_id, subject.tenant),
    )
    gate = cursor.fetchone()
    if not row or not gate or row["workflow_version"] != 2 or not gate["credential"]:
        raise GrantError(403, "provider_stage_grant_missing")
    cipher = PlanCipher(settings.execution_encryption_key.get_secret_value())
    try:
        # Read authorization can confirm historical effects after write authorization expires.
        grant = ConstrainedExecutionGrant.model_validate_json(
            cipher.fernet.decrypt(gate["credential"].encode())
        )
        plan = cipher.open(row["execution_payload"], subject.tenant, call.request_id)
    except (ValueError, InvalidToken) as exc:
        raise GrantError(403, "provider_stage_grant_invalid") from exc
    if (
        call.plan_version != 2
        or grant.purpose != "constrained_execution_v2"
        or grant.gate_id != call.gate_id
        or grant.stage_id != call.stage_id
        or grant.contract_digest != call.contract_digest
        or gate["contract_digest"] != call.contract_digest
        or digest(gate["contract"]) != call.contract_digest
        or call.plan_hash != row["plan_hash"]
        or call.plan_hash != grant.plan_hash
        or call.approved_by != grant.approved_by
        or call.parent_request_id != row["id"]
        or grant.request_id != row["id"]
        or grant.tenant != subject.tenant
        or call.policy_version != grant.policy_version
        or digest(plan.model_dump(mode="json", exclude_unset=True))
        != row["snapshot"].get("execution_plan_hash")
    ):
        raise GrantError(403, "provider_stage_binding_mismatch")
    cursor.execute("SELECT journal FROM execution_runs WHERE request_id=%s", (row["id"],))
    saved = cursor.fetchone()
    journal = saved["journal"] if saved else {}
    step = next((s for s in plan.steps if s.id == call.step_id), None)
    entry = next((s for s in journal.get("steps", []) if s["step_id"] == call.step_id), None)
    if (
        not step
        or not entry
        or step.id not in grant.steps
        or grant.steps != gate["contract"]["steps"]
    ):
        raise GrantError(403, "provider_stage_step_not_allowed")
    from apps.mockcorp.preview import SCHEMAS

    from core.tools.execution import idempotency_key

    try:
        results = {
            s["step_id"]: s["result"] for s in journal["steps"] if s["status"] == "succeeded"
        }
        if not set(step.depends_on) <= set(results):
            raise ValueError("dependency_incomplete")
        resolved = {
            k: results[v.step][v.field] if isinstance(v, Ref) else v
            for k, v in step.arguments.items()
        }
        expected = SCHEMAS[step.operation].model_validate(resolved).model_dump(mode="json")
    except (ValueError, KeyError, TypeError) as exc:
        raise GrantError(403, "provider_stage_arguments_invalid") from exc
    key = idempotency_key(subject.tenant, row["id"], row["plan_hash"], step, expected)
    if entry.get("key") != key:
        raise GrantError(403, "provider_stage_key_invalid")
    return row, gate, grant, step, entry, expected, key


def _expected_step_binding(row, step, expected):
    arguments = step.model_dump(mode="json")["arguments"]
    binding = {
        "operation": step.operation,
        "arguments_digest": arguments_digest(step.operation, arguments),
    }
    refund = (row["snapshot"].get("procurement") or {}).get("refund") or {}
    policy = refund.get("policy")
    if step.operation != "money.refund" or policy not in {"seat_refund_b1", "seat_refund_b2"}:
        return binding

    proof = refund.get("proof")
    if not isinstance(proof, dict) or refund.get("proof_digest") != digest(proof):
        raise GrantError(403, "provider_stage_call_mismatch")
    args = {
        "order_id": refund.get("order_id"),
        "amount_cents": refund.get("amount_cents"),
        "case_id": proof.get("case_id"),
        "proof_digest": refund["proof_digest"],
    }
    review = {}
    if policy == "seat_refund_b2":
        review = {field: proof.get(field) for field in ("review_id", "decision_actor")}
        if not all(isinstance(value, str) and value for value in review.values()):
            raise GrantError(403, "provider_stage_call_mismatch")
        args["review_id"] = review["review_id"]
    if not args["case_id"] or args != arguments or args != expected:
        raise GrantError(403, "provider_stage_call_mismatch")
    binding["seat_refund"] = {
        "policy": policy,
        "proof_digest": args["proof_digest"],
        "case_id": args["case_id"],
        "arguments_digest": arguments_digest(step.operation, args),
        **review,
    }
    return binding


def validate_stage_call(store, settings, subject, call, operation, payload, key):
    with (
        store._connect() as conn,
        conn.cursor(row_factory=dict_row) as cursor,
        _local_http_client() as client,
    ):
        row, gate, grant, step, _entry, expected, stable_key = load(cursor, settings, subject, call)
        if row["snapshot"].get("procurement") and operation.startswith("money."):
            if row["snapshot"]["procurement"].get("refund"):
                from core.procurement.refunds import verify as verify_refund

                asyncio.run(verify_refund(_ReadConnection(conn), row))
            cursor.execute(
                "SELECT gate_id FROM approval_gates WHERE request_id=%s AND gate_id='finance'",
                (row["id"],),
            )
            if cursor.fetchone() and gate["gate_id"] != "finance":
                raise GrantError(403, "procurement_finance_gate_required")
            from core.procurement.policy import current_threshold

            threshold, _version = asyncio.run(
                current_threshold(_ReadConnection(conn), subject.tenant)
            )
            if approval_amount(row["snapshot"]["procurement"]) >= threshold:
                cursor.execute(
                    "SELECT status FROM approval_gates WHERE request_id=%s AND gate_id='finance'",
                    (row["id"],),
                )
                financial = cursor.fetchone()
                if (
                    not financial
                    or financial["status"] not in {"approved", "running"}
                    or gate["gate_id"] != "finance"
                ):
                    raise GrantError(403, "procurement_current_rule_finance_required")
        if (
            operation != step.operation
            or operation not in grant.allowed_operations
            or key != stable_key
            or call.expires_at > gate["expires_at"].timestamp()
            or arguments_digest(operation, payload) != arguments_digest(operation, expected)
            or grant.steps[step.id] != _expected_step_binding(row, step, expected)
        ):
            raise GrantError(403, "provider_stage_call_mismatch")
        from core.assets.operations import ASSET_SCHEMAS

        if operation in ASSET_SCHEMAS:
            binding = grant.resource_bindings.get(step.id)
            if (
                not binding
                or binding.system != operation.split(".")[0]
                or binding.resource_id != payload["resource_id"]
                or binding.snapshot_id != payload["snapshot_id"]
                or binding.expected_version != payload["expected_version"]
            ):
                raise GrantError(403, "provider_asset_resource_binding_mismatch")
            if operation.endswith("restore_asset"):
                from core.assets.evidence import (
                    frozen_restoration,
                    successful_effect,
                )

                replay = cursor.execute(
                    "SELECT 1 FROM mockcorp_receipts WHERE tenant=%s AND key=%s",
                    (subject.tenant, key),
                ).fetchone()
                asyncio.run(
                    frozen_restoration(
                        _ReadConnection(conn),
                        PlanCipher(settings.execution_encryption_key.get_secret_value()),
                        subject.tenant,
                        payload,
                        binding.model_dump(mode="json"),
                        replay=bool(replay),
                    )
                )
                if replay:
                    committed, committed_p = asyncio.run(
                        successful_effect(
                            _ReadConnection(conn),
                            PlanCipher(settings.execution_encryption_key.get_secret_value()),
                            subject.tenant,
                            key,
                        )
                    )
                    if committed["request_id"] != call.request_id or committed_p != payload:
                        raise GrantError(403, "provider_asset_restore_binding_mismatch")
        policy = _CurrentPolicy(settings, client)
        service = approvals_for(settings, policy)
        try:
            asyncio.run(
                verify_runtime(
                    service, _ReadConnection(conn), row, gate, grant, supplier_validation=True
                )
            )
        except ApprovalError as exc:
            raise GrantError(exc.status, exc.detail) from exc
        decision = asyncio.run(
            policy.authorize(
                PolicyQuery(
                    subject=grant.to_service_subject(),
                    action=operation,
                    resource=PolicyResource(type=operation.split(".")[0]),
                    context=PolicyContext(
                        plan_hash=grant.plan_hash, service_grant=grant.to_opa_grant()
                    ),
                )
            )
        )
        if not decision.allow:
            raise GrantError(403, "provider_policy_denied")


def read_stage_receipt(store, settings, subject, call, payload):
    with (
        store._connect() as conn,
        conn.cursor(row_factory=dict_row) as cursor,
        _local_http_client() as client,
    ):
        _row, _gate, grant, step, entry, expected, key = load(cursor, settings, subject, call)
        if (
            call.operation != "execution.receipt"
            or payload != {"key": key}
            or not entry.get("outcome_unknown")
        ):
            raise GrantError(403, "receipt_read_scope_invalid")
        # Dedicated, short-lived service read authority; no personal token or write grant renewal.
        read_grant = grant.to_opa_grant() | {
            "allowed_operations": ["execution.receipt"],
            "issued_at": datetime.fromtimestamp(call.issued_at, UTC).isoformat(),
            "expires_at": datetime.fromtimestamp(call.expires_at, UTC).isoformat(),
        }
        policy = _CurrentPolicy(settings, client)
        decision = asyncio.run(
            policy.authorize(
                PolicyQuery(
                    subject=subject,
                    action="execution.receipt",
                    resource=PolicyResource(type="receipt", id=key),
                    context=PolicyContext(plan_hash=call.plan_hash, service_grant=read_grant),
                )
            )
        )
        if not decision.allow:
            raise GrantError(403, "receipt_read_policy_denied")
        # Serialize with provider commits; this read never mutates business state/receipts.
        cursor.execute(
            "SELECT tenant FROM mockcorp_state WHERE tenant=%s FOR SHARE", (subject.tenant,)
        )
        cursor.execute(
            "SELECT fingerprint,status_code,response FROM mockcorp_receipts WHERE "
            "tenant=%s AND key=%s",
            (subject.tenant, key),
        )
        receipt = cursor.fetchone()
        if not receipt:
            return {"status": "missing"}
        fingerprint = hashlib.sha256(
            json.dumps(
                {"operation": step.operation, "payload": expected},
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        if (
            receipt["fingerprint"] != fingerprint
            or not 200 <= receipt["status_code"] < 300
            or receipt["response"].get("operation") != step.operation
            or receipt["response"].get("dry_run") is not False
        ):
            raise GrantError(409, "receipt_binding_invalid")
        return {"status": "committed", "result_id": receipt["response"]["result"]["id"]}
