"""Version-2 lifecycle on the existing approval, execution and job stores."""

import json
from datetime import UTC, datetime, timedelta

from cryptography.fernet import InvalidToken
from langgraph.types import Command
from psycopg.types.json import Jsonb

from core.errors import ApprovalError
from core.graph.approval import build_stage_graph
from core.graph.approval_service import digest
from core.graph.contracts import QuoteVersionBinding, ResourceVersionBinding
from core.memory.organization import ensure_active_member, managed_departments_for
from core.policy.opa_client import PolicyContext, PolicyQuery, PolicyResource
from core.procurement.routing import can_confirm_purchase, uses_manager_routing
from core.tools.grant import GrantError
from core.tools.payload import ConstrainedExecutionGrant
from core.tools.preview_auth import step_bindings

TERMINAL = {"rejected", "cancelled", "expired", "blocked", "succeeded"}


def confirmation_input(request):
    return request.model_copy(
        update={"auto_execute": False, "confirmed_plan_digest": None, "auto_confirmation": None}
    ).model_dump(mode="json")


def issue_confirmation(service, request, subject, plan, snapshot):
    """Bind the unredacted plan/input without exposing PII in a client digest."""
    payload = {
        "purpose": "workflow_confirmation_v2",
        "tenant": subject.tenant,
        "actor": subject.id,
        "subject_digest": digest(subject.model_dump(mode="json")),
        "input_hash": digest(confirmation_input(request)),
        "execution_plan_hash": digest(plan.model_dump(mode="json")),
        "summary_digest": digest(snapshot["plan"]),
        "onboarding_context_digest": digest(snapshot["onboarding_p5"])
        if snapshot.get("onboarding_p5")
        else None,
        "expires_at": (datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
    }
    return service.cipher.fernet.encrypt(json.dumps(payload).encode()).decode()


def verify_confirmation(service, request, subject, plan, snapshot):
    try:
        token = json.loads(
            service.cipher.fernet.decrypt((request.auto_confirmation or "").encode())
        )
        if (
            token["purpose"] != "workflow_confirmation_v2"
            or token["tenant"] != subject.tenant
            or token["actor"] != subject.id
            or token["subject_digest"] != digest(subject.model_dump(mode="json"))
            or token["input_hash"] != digest(confirmation_input(request))
            or token["execution_plan_hash"] != digest(plan.model_dump(mode="json"))
            or token["summary_digest"] != digest(snapshot["plan"])
            or token.get("onboarding_context_digest")
            != (digest(snapshot["onboarding_p5"]) if snapshot.get("onboarding_p5") else None)
            or datetime.fromisoformat(token["expires_at"]) <= datetime.now(UTC)
        ):
            raise ValueError("confirmation_binding_invalid")
    except (InvalidToken, ValueError, KeyError, TypeError) as exc:
        raise ApprovalError(409, "confirmed_plan_changed_or_expired") from exc


async def event(
    conn,
    row,
    key,
    status,
    *,
    gate_id=None,
    step_id=None,
    actor="svc:workflow",
    details=None,
    **summary,
):
    # Serialize cursor allocation and commit within one request, including cancellation
    # which intentionally does not acquire the long-lived execution lock.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
        ("workflow-events:" + row["tenant"] + ":" + row["id"],),
    )
    await conn.execute(
        "INSERT INTO "
        "workflow_events(request_id,tenant,event_key,gate_id,step_id,actor,status,summary) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(request_id,event_key) DO NOTHING",
        (
            row["id"],
            row["tenant"],
            key,
            gate_id,
            step_id,
            actor,
            status,
            Jsonb({**summary, **(details or {})}),
        ),
    )


async def gates(conn, request_id):
    return await (
        await conn.execute(
            "SELECT * FROM approval_gates WHERE request_id=%s ORDER BY ordinal", (request_id,)
        )
    ).fetchall()


def procurement_contracts(row, plan, procurement):
    """P7 routing: low amount needs one department lead; high amount adds finance.

    The branch is decided from the threshold frozen into this snapshot, never from
    the supplier's current price list or the tenant's current configuration.
    """
    if any(not step.operation.startswith("money.") for step in plan.steps) and not row[
        "snapshot"
    ].get("onboarding_p5"):
        raise ApprovalError(409, "procurement_plan_contains_non_payment_step")
    department = procurement["department_id"]
    bindings = step_bindings(plan)
    from core.procurement.intake import ProcurementContext, quote_bindings

    context = ProcurementContext.model_validate(procurement)
    quotes = quote_bindings(context)
    from core.procurement.revisions import approval_amount

    total = approval_amount(procurement)
    payment_steps = [s.id for s in plan.steps if s.operation.startswith("money.")]
    needs_finance = context.high_amount or context.refund is not None
    groups = [("procurement", [] if needs_finance else payment_steps, "team_lead.approve")]
    if needs_finance:
        groups.append(("finance", payment_steps, "finance.approve"))
    refund = procurement.get("refund") or {}
    excluded = []
    if refund.get("policy") in {"seat_refund_b1", "seat_refund_b2"}:
        from core.tools.grant import arguments_digest

        proof = refund.get("proof") or {}
        args = {
            "order_id": refund["order_id"],
            "amount_cents": refund["amount_cents"],
            "case_id": proof.get("case_id"),
            "proof_digest": refund.get("proof_digest"),
        }
        if refund["policy"] == "seat_refund_b2":
            args["review_id"] = proof.get("review_id")
        if (
            len(plan.steps) != 1
            or plan.steps[0].operation != "money.refund"
            or plan.steps[0].arguments != args
            or refund.get("proof_digest") != digest(proof)
        ):
            raise ApprovalError(409, "seat_refund_frozen_proof_mismatch")
        bindings[plan.steps[0].id]["seat_refund"] = {
            "policy": refund["policy"],
            "proof_digest": refund["proof_digest"],
            "case_id": proof["case_id"],
            **(
                {"review_id": proof["review_id"], "decision_actor": proof["decision_actor"]}
                if refund["policy"] == "seat_refund_b2"
                else {}
            ),
            "arguments_digest": arguments_digest("money.refund", args),
        }
    result = []
    for ordinal, (name, ids, capability) in enumerate(groups, 1):
        result.append(
            {
                "tenant": row["tenant"],
                "request_id": row["id"],
                "plan_version": 2,
                "plan_hash": row["plan_hash"],
                "gate_id": name,
                "stage_id": name,
                "confirmation_only": needs_finance and name == "procurement",
                "ordinal": ordinal,
                "steps": {sid: bindings[sid] for sid in ids},
                "required_capabilities": [capability],
                "candidate_scope": {
                    "department_id": department,
                    "exclude_requester": True,
                    "exclude_prior_approvers": True,
                    **({"excluded_actor_ids": excluded} if excluded else {}),
                    "amount_cents": total,
                    "threshold_cents": context.threshold_cents,
                    "business_type": "procurement",
                    "policy_version": context.policy_version,
                },
                "pass_condition": "one_current_qualified_independent_approver",
                "expires_at": row["expires_at"].isoformat(),
                "resource_bindings": {},
                "quote_bindings": {
                    sid: quotes[sid].model_dump(mode="json") for sid in ids if sid in quotes
                },
            }
        )
    return result


def frozen_contracts(row, plan, department):
    from core.assets.operations import (
        ASSET_SCHEMAS,
        FOUNDATION_ACTIONS,
        SEAT_REBIND,
        SingleSeatCondition,
        SingleSeatRebind,
    )

    if case := row["snapshot"].get("seat_aftercare"):
        if (
            not department
            or row["snapshot"].get("asset_mode") != "asset_operations_v1"
            or any(row["snapshot"].get(k) for k in ("procurement", "onboarding_p5", "lifecycle"))
            or len(plan.steps) != 1
        ):
            raise ApprovalError(409, "seat_aftercare_contract_invalid")
        step = plan.steps[0]
        stop = case.get("kind") == "refund_stop"
        try:
            p = (SingleSeatCondition if stop else SingleSeatRebind).model_validate(step.arguments)
            asset_bindings = row["snapshot"]["asset_bindings"]
            resource = ResourceVersionBinding.model_validate(asset_bindings[step.id])
        except (ValueError, KeyError) as exc:
            raise ApprovalError(409, "seat_aftercare_contract_invalid") from exc
        if (
            step.operation != ("money.unbind_seat" if stop else SEAT_REBIND)
            or (stop and step.reversibility != "irreversible")
            or step.depends_on
            or step.risk != "high"
            or p.case_digest != digest(case)
            or case["handler"] != row["requester"]
            or set(asset_bindings) != {step.id}
            or resource.system != "money"
            or resource.resource_id != p.resource_id
            or resource.snapshot_id != p.snapshot_id
            or resource.expected_version != p.expected_version
            or resource.version != p.expected_version
            or p.resource_id != "user_binding:" + case["selection"]["seat_id"]
            or p.person_id != case["selection"]["holder_person_id"]
            or department != case["selection"]["department_id"]
        ):
            raise ApprovalError(409, "seat_aftercare_contract_invalid")
        return [
            {
                "tenant": row["tenant"],
                "request_id": row["id"],
                "plan_version": 2,
                "plan_hash": row["plan_hash"],
                "gate_id": "access",
                "stage_id": "access",
                "ordinal": 1,
                "steps": step_bindings(plan),
                "required_capabilities": (
                    ["team_lead.approve"] if stop else ["finance.approve"]
                ),
                "candidate_scope": {
                    "department_id": department,
                    "exclude_requester": True,
                    "exclude_prior_approvers": True,
                    "excluded_actor_ids": sorted(
                        {row["requester"], case["selection"]["requester"]}
                    ),
                },
                "pass_condition": "one_current_qualified_independent_approver",
                "expires_at": row["expires_at"].isoformat(),
                "resource_bindings": asset_bindings,
                "quote_bindings": {},
            }
        ]

    procurement = row["snapshot"].get("procurement")
    if procurement:
        financial = procurement_contracts(row, plan, procurement)
        if row["snapshot"].get("onboarding_p5"):
            unpaid = plan.model_copy(
                update={"steps": [s for s in plan.steps if not s.operation.startswith("money.")]}
            )
            base_row = {
                **row,
                "snapshot": {k: v for k, v in row["snapshot"].items() if k != "procurement"},
            }
            prior = frozen_contracts(base_row, unpaid, department)
            for gate in financial:
                gate["ordinal"] += len(prior)
            return [*prior, *financial]
        return financial

    if row["snapshot"].get("lifecycle"):
        from core.access_lifecycle.runtime import contracts

        return contracts(row, plan, department)

    onboarding = row["snapshot"].get("onboarding_p5")
    if onboarding:
        bindings = step_bindings(plan)
        ordinary = [s for s in plan.steps if s.risk != "high"]
        elevated = [s for s in plan.steps if s.risk == "high"]
        if (
            not department
            or (not ordinary and not onboarding.get("continuation"))
            or any(s.operation.startswith("money.") for s in plan.steps)
        ):
            raise ApprovalError(409, "p5_onboarding_plan_outside_supported_scope")
        groups = [("foundation", ordinary, "team_lead.approve")]
        if elevated:
            groups.append(("access", elevated, "security_admin.approve"))
        completed = set()
        result = []
        for ordinal, (name, steps, capability) in enumerate(groups, 1):
            ids = {s.id for s in steps}
            if any(set(s.depends_on) - completed - ids for s in steps):
                raise ApprovalError(409, "p5_stage_dependency_invalid")
            result.append(
                {
                    "tenant": row["tenant"],
                    "request_id": row["id"],
                    "plan_version": 2,
                    "plan_hash": row["plan_hash"],
                    "gate_id": name,
                    "stage_id": name,
                    **({"confirmation_only": True} if not steps else {}),
                    "ordinal": ordinal,
                    "steps": {sid: bindings[sid] for sid in ids},
                    "required_capabilities": [capability],
                    "candidate_scope": {
                        "department_id": department,
                        "exclude_requester": True,
                        "exclude_prior_approvers": True,
                        "target_person_ids": [r["person_id"] for r in onboarding["hr_records"]],
                    },
                    "pass_condition": "one_current_qualified_independent_approver",
                    "expires_at": row["expires_at"].isoformat(),
                    "resource_bindings": {},
                    "quote_bindings": {},
                    "hr_record_versions": [
                        {"person_id": r["person_id"], "version": r["version"]}
                        for r in onboarding["hr_records"]
                    ],
                    "template_version": onboarding["template_version"],
                    "effective_at": onboarding["effective_at"],
                }
            )
            completed.update(ids)
        return result

    asset_mode = row["snapshot"].get("asset_mode") == "asset_operations_v1"
    bindings = step_bindings(plan)
    accepted = {
        "identity.create_user",
        "identity.create_mailbox",
        "code.invite_member",
        "ticket.create_ticket",
    }
    if asset_mode:
        accepted = set(ASSET_SCHEMAS)
    if (
        not department
        or any(s.operation not in accepted for s in plan.steps)
        or any(s.arguments.get("permission") == "admin" for s in plan.steps)
    ):
        raise ApprovalError(409, "auto_mode_requires_unpaid_onboarding")
    foundation = [
        s.id
        for s in plan.steps
        if (
            s.operation in FOUNDATION_ACTIONS if asset_mode else s.operation.startswith("identity.")
        )
    ]
    access = [s.id for s in plan.steps if s.id not in foundation]
    if (
        not foundation
        or not access
        or any(
            dep not in foundation for s in plan.steps if s.id in foundation for dep in s.depends_on
        )
    ):
        raise ApprovalError(409, "stage_dependency_invalid")
    return [
        {
            "tenant": row["tenant"],
            "request_id": row["id"],
            "plan_version": 2,
            "plan_hash": row["plan_hash"],
            "gate_id": name,
            "stage_id": name,
            "ordinal": ordinal,
            "steps": {sid: bindings[sid] for sid in ids},
            "required_capabilities": [capability],
            "candidate_scope": {
                "department_id": department,
                "exclude_requester": True,
                "exclude_prior_approvers": True,
            },
            "pass_condition": "one_current_qualified_independent_approver",
            "expires_at": row["expires_at"].isoformat(),
            "resource_bindings": {sid: row["snapshot"]["asset_bindings"][sid] for sid in ids}
            if asset_mode
            else {},
            "quote_bindings": {},
        }
        for ordinal, name, ids, capability in (
            (1, "foundation", foundation, "team_lead.approve"),
            (
                2,
                "access",
                access,
                "finance.approve"
                if asset_mode
                and any(s.operation.startswith("money.") for s in plan.steps if s.id in access)
                else "security_admin.approve",
            ),
        )
    ]


async def initialize(service, conn, row, plan, subject):
    member = await ensure_active_member(conn, subject)
    department = (row["snapshot"].get("facts") or {}).get("department_id") or (member or {}).get(
        "department_id"
    )
    contracts = frozen_contracts(row, plan, department)
    first_gate = contracts[0]["gate_id"]
    if row["snapshot"].get("lifecycle"):
        from core.access_lifecycle.runtime import acquire

        await acquire(conn, row)
    intent = {
        "mode": _mode(row),
        "plan_hash": row["plan_hash"],
        "confirmed_plan_digest": digest(row["snapshot"]["plan"]),
        "authorized_by": subject.id,
        "subject": subject.model_dump(mode="json"),
        "expires_at": row["expires_at"].isoformat(),
    }
    await conn.execute(
        "UPDATE approval_requests SET "
        "workflow_version=2,auto_intent=%s,current_gate=%s WHERE id=%s",
        (Jsonb(intent), first_gate, row["id"]),
    )
    row.update(workflow_version=2, auto_intent=intent, current_gate=first_gate)
    for contract in contracts:
        await conn.execute(
            "INSERT INTO "
            "approval_gates(request_id,gate_id,tenant,ordinal,contract,contract_digest,expires_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (
                row["id"],
                contract["gate_id"],
                row["tenant"],
                contract["ordinal"],
                Jsonb(contract),
                digest(contract),
                row["expires_at"],
            ),
        )
    await queue(conn, row, subject)
    await event(
        conn,
        row,
        "submitted",
        "submitted",
        actor=subject.id,
        plan_hash=row["plan_hash"],
        mode=intent["mode"],
    )


async def queue(conn, row, subject):
    await conn.execute(
        "INSERT INTO "
        "background_jobs(request_id,tenant,actor,role,plan_hash,authorized_at,expires_at,status) "
        "VALUES (%s,%s,%s,%s,%s,now(),%s,'queued') ON CONFLICT(request_id) DO UPDATE SET "
        "status='queued',due_at=now(),failures=0,last_error=NULL,updated_at=now()",
        (row["id"], row["tenant"], subject.id, subject.role, row["plan_hash"], row["expires_at"]),
    )


async def context(service, conn, row, gate, subject, *, replay=False):
    contract = gate["contract"]
    member = await ensure_active_member(conn, subject)
    depts = await managed_departments_for(conn, subject)
    department = contract["candidate_scope"]["department_id"]
    prior = [
        g["decision"]["actor"]
        for g in await gates(conn, row["id"])
        if g["ordinal"] < gate["ordinal"] and g["decision"]
    ]
    eligible = bool(member and department in depts)
    is_target = subject.id in set(contract["candidate_scope"].get("target_person_ids", []))
    if is_target or subject.id in contract["candidate_scope"].get("excluded_actor_ids", []):
        eligible = False
    if gate["gate_id"] == "foundation":
        eligible = eligible and bool(member and member["is_lead"])
    if row["snapshot"].get("procurement") and gate["gate_id"] in {"procurement", "finance"}:
        if gate["gate_id"] == "procurement":
            if uses_manager_routing(row):
                eligible = not is_target and await can_confirm_purchase(
                    service, conn, row, subject, member, department
                )
                if eligible and department not in depts:
                    # An explicit reporting line covers this request, not the department tree.
                    depts = [*depts, department]
            else:
                eligible = eligible and bool(member and member["is_lead"])
        prior = [
            g["decision"]["actor"]
            for g in await gates(conn, row["id"])
            if g["ordinal"] < gate["ordinal"]
            and g["gate_id"] in {"procurement", "finance"}
            and g["decision"]
        ]
        if subject.id in contract["candidate_scope"].get("excluded_actor_ids", []):
            eligible = False
        return _procurement_context(row, gate, depts, prior, eligible, replay=replay)
    return PolicyContext(
        gate_id=gate["gate_id"],
        required_capabilities=contract["required_capabilities"],
        candidate_eligible=eligible,
        requester_id=row["requester"],
        target_department=department,
        managed_departments=depts,
        prior_approvers=prior,
        plan_hash=row["plan_hash"],
        idempotent_replay=True if replay else None,
        decided_by=(gate["decision"] or {}).get("actor"),
        business_type="onboarding",
    )


def _procurement_context(row, gate, depts, prior, eligible, *, replay):
    """Same policy inputs as every other stage, plus the frozen amount and rule.

    `high_amount` and `amount_cents` come from the snapshot, so a later threshold
    change cannot silently re-route or re-scope an approval that is already pending.
    """
    contract = gate["contract"]
    scope = contract["candidate_scope"]
    amount = scope["amount_cents"]
    # Finance gate only exists on the high-amount branch; the amount gate itself is
    # re-evaluated by OPA from the frozen threshold, not from live configuration.
    return PolicyContext(
        gate_id=gate["gate_id"],
        required_capabilities=contract["required_capabilities"],
        candidate_eligible=eligible,
        requester_id=row["requester"],
        target_department=scope["department_id"],
        managed_departments=depts,
        prior_approvers=prior,
        plan_hash=row["plan_hash"],
        idempotent_replay=True if replay else None,
        decided_by=(gate["decision"] or {}).get("actor"),
        business_type="procurement",
        amount_cents=amount,
        threshold_cents=scope["threshold_cents"],
        currency=row["snapshot"]["procurement"].get("currency", "CNY"),
        policy_version=scope.get(
            "policy_version", row["snapshot"]["procurement"].get("policy_version")
        ),
        requires_security=False,
        has_qualified_approver=True,
    )


async def require_gate(service, conn, row, gate, subject, *, replay=False):
    await service.readable(row, subject, conn=conn)
    ctx = await context(service, conn, row, gate, subject, replay=replay)
    decision = await service.policy.authorize(
        PolicyQuery(
            subject=subject,
            action="approval.decide",
            resource=PolicyResource(type="approval_request", id=row["id"]),
            context=ctx,
        )
    )
    if decision.degraded:
        raise ApprovalError(503, "stage_policy_unavailable")
    if not decision.allow:
        raise ApprovalError(403, decision.reason)


async def candidates(service, conn, row, gate):
    result = []
    for value in service.approver_candidates():
        subject = service.current_subject(value.get("id"), row["tenant"])
        if subject is None or not subject.active:
            continue
        try:
            await require_gate(service, conn, row, gate, subject)
            result.append(subject.id)
        except ApprovalError as exc:
            if exc.status == 503:
                raise
    return sorted(set(result))


def check_plan(row):
    if digest(row["snapshot"]) != row["plan_hash"]:
        raise ApprovalError(409, "approval_plan_changed")
    intent = row["auto_intent"] or {}
    expected_modes = {"limited_onboarding_v2", "asset_operations_v1", "procurement_v1"}
    if (
        intent.get("plan_hash") != row["plan_hash"]
        or intent.get("confirmed_plan_digest") != digest(row["snapshot"]["plan"])
        or intent.get("mode") != _mode(row)
        or intent.get("mode") not in expected_modes
    ):
        raise ApprovalError(403, "auto_intent_binding_invalid")


def _mode(row):
    if row["snapshot"].get("procurement"):
        return "procurement_v1"
    return row["snapshot"].get("asset_mode", "limited_onboarding_v2")


async def sync_graph(service, conn, legacy_graph, row):
    check_plan(row)
    gate_ids = tuple(g["gate_id"] for g in await gates(conn, row["id"]))
    graph = build_stage_graph(legacy_graph.checkpointer, gate_ids)
    config = service.config(row["id"])
    state = await graph.aget_state(config)
    if not state.values:
        await graph.ainvoke(
            {
                "request_id": row["id"],
                "plan_hash": row["plan_hash"],
                "status": "awaiting_approval",
                "trace": [],
            },
            config,
        )
    for _ in range(4 * len(gate_ids) + 2):
        state = await graph.aget_state(config)
        if not state.next:
            return state
        name = state.next[0]
        if not any(t.interrupts for t in state.tasks):
            await graph.ainvoke(None, config)
            continue
        prefix, gate_id = name.split("_", 1)
        gate = next(g for g in await gates(conn, row["id"]) if g["gate_id"] == gate_id)
        if prefix == "gate" and gate["decision"]:
            # Completed effects remain facts even if old approvers have since left.
            if gate["status"] != "completed" and gate["decision"]["decision"] == "approve":
                actor = service.current_subject(gate["decision"]["actor"], row["tenant"])
                if actor is None:
                    raise ApprovalError(403, "approval_authority_revoked")
                await require_gate(service, conn, row, gate, actor, replay=True)
            await graph.ainvoke(Command(resume=gate["decision"]), config)
        elif prefix == "stage" and gate["status"] == "completed":
            await graph.ainvoke(Command(resume={"gate_id": gate_id, "status": "completed"}), config)
        else:
            return state
    raise ApprovalError(409, "stage_checkpoint_inconsistent")


async def waiting(service, conn, row, gate, *, park_job=False):
    if gate["decision"] or row["status"] in TERMINAL:
        return
    found = await candidates(service, conn, row, gate)
    status = "awaiting_approval" if found else "pending_assignment"
    async with conn.transaction():
        # Candidate checks can yield while cancellation commits on another connection.
        # Serialize both the waiting state and its parked job with that cancellation.
        latest = await (
            await conn.execute(
                "SELECT status,current_gate FROM approval_requests WHERE id=%s FOR UPDATE",
                (row["id"],),
            )
        ).fetchone()
        if latest["status"] in TERMINAL or latest["current_gate"] != gate["gate_id"]:
            row.update(latest)
            return
        await conn.execute(
            "UPDATE approval_requests SET status=%s,current_gate=%s WHERE id=%s",
            (status, gate["gate_id"], row["id"]),
        )
        await event(
            conn,
            row,
            "waiting:" + gate["gate_id"] + ":" + status,
            status,
            gate_id=gate["gate_id"],
            reason="awaiting_qualified_approver" if found else "no_qualified_approver",
        )
        if park_job:
            await conn.execute(
                "UPDATE background_jobs SET status='waiting',due_at=%s,updated_at=now() "
                "WHERE request_id=%s",
                (gate["expires_at"], row["id"]),
            )
    row.update(status=status, current_gate=gate["gate_id"])


def _without_execution_credentials(value):
    """Closed workflows need the business evidence, not the keys used to execute it."""
    if isinstance(value, dict):
        return {
            k: _without_execution_credentials(v)
            for k, v in value.items()
            if not (
                k in {"key", "receipt_key", "payment_receipt_key", "idempotency_key"}
                and isinstance(v, str)
                and v.startswith("cf7:")
            )
        }
    if isinstance(value, list):
        return [_without_execution_credentials(v) for v in value]
    return value


async def view(
    service,
    conn,
    row,
    subject,
    state=None,
    *,
    can_resolve: bool = False,
    can_resolve_request: bool = False,
    visible_batches: set[str] | None = None,
):
    entries = await gates(conn, row["id"])
    current = next((g for g in entries if g["gate_id"] == row["current_gate"]), None)
    available = []
    if current and not current["decision"] and row["status"] not in TERMINAL:
        available = await candidates(service, conn, row, current)
    result = service.view(row)
    result["can_check_late_receipts"] = False
    from core.graph.corrections import project

    result["corrections"] = await project(conn, row["tenant"], "approval", row["id"])
    result["can_return_correction"] = subject.id in available
    if (
        current
        and row["status"] in {"blocked", "cancelled", "expired"}
        and (row["snapshot"].get("procurement") or row["snapshot"].get("onboarding_p5"))
    ):
        try:
            await require_gate(service, conn, row, current, subject, replay=True)
            result["can_return_correction"] = not any(
                c["source_id"] == row["id"] for c in result["corrections"]
            )
        except ApprovalError as exc:
            if exc.status not in {403, 404}:
                raise
    result.update(
        workflow_version=2,
        auto_execute=True,
        snapshot=row["snapshot"],
        current_gate=row["current_gate"],
        gates=[
            {
                "gate_id": g["gate_id"],
                "ordinal": g["ordinal"],
                "status": g["status"],
                "contract": g["contract"],
                "contract_digest": g["contract_digest"],
                "decision": g["decision"],
            }
            for g in entries
        ],
        candidate_ids=available,
        can_decide=subject.id in available,
        waiting_reason=("no_qualified_approver" if not available else "awaiting_qualified_approver")
        if current and not current["decision"]
        else row["status"],
        executable=False,
        recovery_needed=False,
    )
    if (
        row["status"] in {"submitted", "awaiting_approval", "pending_assignment"}
        and current
        and not current["decision"]
    ):
        result["status"] = "awaiting_approval" if available else "pending_assignment"
        result["routing_status"] = result["status"]
    saved = await (
        await conn.execute("SELECT journal FROM execution_runs WHERE request_id=%s", (row["id"],))
    ).fetchone()
    result["execution"] = saved["journal"] if saved else None
    from core.graph.business_changes import confirmed_changes

    result["business_changes"] = [
        *result.get("business_changes", []),
        *await confirmed_changes(conn, row, result["execution"]),
    ]
    if (
        row["status"] in TERMINAL
        and any(
            e.get("attempts") or e.get("key") for e in (result["execution"] or {}).get("steps", [])
        )
        and row["status"] != "succeeded"
    ):
        qualified = []
        for candidate in service.approver_candidates():
            actor = service.current_subject(candidate.get("id"), row["tenant"])
            if not actor or not actor.active:
                continue
            try:
                if not await ensure_active_member(conn, actor):
                    continue
                await service.readable(row, actor, conn=conn)
                await service.require(actor, "approval.reconcile", row["id"])
            except ApprovalError as exc:
                if exc.status not in {403, 404}:
                    raise
                continue
            qualified.append(actor.id)
        result["followup"] = {
            "action": "approval.reconcile",
            "candidate_ids": sorted(set(qualified)),
            "status": "qualified_contacts" if qualified else "pending_assignment",
        }
    if row["snapshot"].get("procurement"):
        from core.procurement import manual_closure
        from core.procurement.delivery import summary

        closure = await manual_closure.load_manual_closure(conn, row["tenant"], row["id"])
        can_revise = False
        refundable_orders = []
        if row["snapshot"]["procurement"].get("refund"):
            result["procurement_result"] = summary(row, result["execution"])
        else:
            from core.procurement.operations import (
                journal,
                revision_source_eligible,
                verified_refundable_order,
            )
            from core.procurement.paid_allocation import project_batches, single_purchase
            from core.procurement.receipt_evidence import AllocationEvidence
            from core.procurement.revisions import inspect_retained, payment_proof

            check_binds = single_purchase(row) or bool(
                row["snapshot"]["procurement"].get("allocation_order_id")
            )
            allocation_evidence = AllocationEvidence()
            try:
                evidence, reason = await inspect_retained(
                    conn,
                    service,
                    row,
                    allocation=check_binds,
                    evidence=allocation_evidence,
                )
            except ApprovalError as exc:
                if exc.status != 409:
                    raise
                evidence, reason = {}, exc.detail
            result["procurement_result"] = summary(
                row, result["execution"], settled=allocation_evidence.settled
            )
            if reason:
                result["revision_scope"] = {"available": False, "reason": reason}
            else:
                result["revision_scope"] = {"payment_proof": payment_proof(row, evidence)}
                if row["status"] in TERMINAL or evidence["orders"]:
                    result["revision_scope"].update(available=True, **evidence)
            allocation = await project_batches(
                conn,
                service,
                subject,
                row,
                evidence,
                result["procurement_result"],
                reason,
                evidence=allocation_evidence,
            )
            if allocation:
                result["allocation_scope"] = allocation
            pending = result["procurement_result"].get("pending_verification") or []
            if pending:
                from core.procurement.allocation_verification import can_check_pending

                result["can_check_allocation"] = (
                    not (allocation or {}).get("forbidden")
                    and (allocation or {}).get("reason") != "approval_not_found"
                    and await can_check_pending(conn, service, row, subject, pending)
                )
            orders = result["procurement_result"].get("orders")
            if (
                orders
                and not pending
                and (
                    row["requester"] == subject.id
                    or (
                        subject.has_role("finance")
                        and await service.permitted(subject, "money.read_ledger")
                    )
                )
                and await service.permitted(subject, "approval.create")
            ):
                try:
                    entries = await journal(conn, row, service=service)
                except ApprovalError as exc:
                    if exc.status != 409:
                        raise
                else:
                    paid_orders = {
                        entry["result"]["id"]: entry
                        for entry in entries
                        if entry["operation"] == "money.create_order"
                        and entry["status"] == "succeeded"
                    }
                    for order_id in orders:
                        payment = paid_orders.get(order_id)
                        if payment is None:
                            continue
                        try:
                            original = await verified_refundable_order(
                                conn, service, row["tenant"], order_id, payment["key"]
                            )
                        except ApprovalError as exc:
                            if exc.status != 409:
                                raise
                            continue
                        order = original["value"]
                        if order["total_cents"] - order["refunded_cents"] > 0:
                            refundable_orders.append(order_id)
            if (
                row["requester"] == subject.id
                and not row["snapshot"].get("onboarding_p5")
                and row["status"] != "succeeded"
                and not pending
            ):
                try:
                    await revision_source_eligible(conn, service, row)
                except ApprovalError as exc:
                    if exc.status != 409:
                        raise
                else:
                    can_revise = await service.permitted(subject, "approval.create")
        result["refundable_orders"] = refundable_orders
        result["can_revise"] = can_revise
        checks = await (
            await conn.execute(
                "SELECT policy_version,threshold_cents,state,observed_at FROM "
                "procurement_rule_checks WHERE request_id=%s ORDER BY "
                "observed_at,policy_version",
                (row["id"],),
            )
        ).fetchall()
        result["procurement_rule_checks"] = checks
        relations = await (
            await conn.execute(
                "SELECT a.*,r.parent_request_id,r.request_id AS child_request_id,r.reason "
                "FROM procurement_revisions r JOIN approval_requests a ON a.id=CASE "
                "WHEN r.parent_request_id=%s THEN r.request_id ELSE r.parent_request_id END "
                "WHERE r.tenant=%s AND (r.parent_request_id=%s OR r.request_id=%s) "
                "ORDER BY r.created_at,r.request_id",
                (row["id"], row["tenant"], row["id"], row["id"]),
            )
        ).fetchall()
        visible_relations = []
        for related in relations:
            try:
                await service.readable(related, subject, conn=conn)
            except ApprovalError as exc:
                if exc.status not in {403, 404}:
                    raise
                continue
            visible_relations.append(
                {
                    "id": related["id"],
                    "status": related["status"],
                    "kind": "refund"
                    if related["reason"] == "refund_for_original_payment"
                    else "revision",
                    "direction": "successor"
                    if related["parent_request_id"] == row["id"]
                    else "parent",
                }
            )
        result["procurement_relations"] = visible_relations
        result["can_manual_close"] = False
        result["manually_closed"] = bool(closure)
        if closure:
            if closure["request_id"] == row["id"]:
                result["manual_closure"] = await manual_closure.project(
                    conn, subject, closure, visible_batches=visible_batches
                )
                result["can_check_late_receipts"] = bool(
                    can_resolve_request and result["manual_closure"]["current_unverified_seats"] > 0
                )
                # Supplementary receipts affect only the current counts in manual_closure.
                delivery = result["procurement_result"]
                snapshot = closure["closure_snapshot"]
                delivery.update(
                    expected_seats=snapshot["expected_seats"],
                    delivered_seats=snapshot["delivered_seats"],
                )
                if delivery["status"] == "delivered" and snapshot["unverified_seats"]:
                    delivery["status"] = "partially_delivered"
            result.update(
                can_decide=False,
                can_revise=False,
                can_check_allocation=False,
                can_return_correction=False,
                allocation_scope={"available": False, "reason": manual_closure.CLOSED},
                revision_scope={"available": False, "reason": manual_closure.CLOSED},
            )
        else:
            result["can_manual_close"] = await manual_closure.can_close(
                conn, row, result["procurement_result"], can_resolve=can_resolve
            )
    job = await (
        await conn.execute(
            "SELECT last_error FROM background_jobs WHERE request_id=%s", (row["id"],)
        )
    ).fetchone()
    if job and job["last_error"]:
        result["waiting_reason"] = job["last_error"]
    if row["snapshot"].get("onboarding_p5"):
        from core.graph.onboarding_rollback import read_summary

        result["related_rollbacks"] = await read_summary(conn, row)
    if state is not None:
        result.update(
            next=list(state.next),
            interrupted=any(t.interrupts for t in state.tasks),
            checkpoint_id=(state.config or {}).get("configurable", {}).get("checkpoint_id"),
        )
    from core.graph.business_projection import payment_evidence
    from core.graph.business_projection import project as business_projection

    payments = await payment_evidence(conn, row, result)
    result["business"] = business_projection(result, payments=payments)
    result["business"]["payments"] = payments
    if result.get("manually_closed"):
        return _without_execution_credentials(result)
    return result


async def decide(service, conn, graph, row, choice, subject):
    check_plan(row)
    if choice.plan_hash != row["plan_hash"]:
        raise ApprovalError(409, "approval_plan_changed")
    entries = await gates(conn, row["id"])
    gate = next((g for g in entries if g["gate_id"] == choice.gate_id), None)
    if gate is None:
        raise ApprovalError(409, "gate_id_required_or_unknown")
    replay = service._is_replay({"decision": gate["decision"]}, choice, subject)
    await require_gate(service, conn, row, gate, subject, replay=replay)
    if gate["decision"]:
        if not replay:
            raise ApprovalError(409, "approval_already_decided")
        if datetime.now(UTC) >= gate["expires_at"]:
            raise ApprovalError(409, "approval_expired")
        # No checkpoint advancement or scheduling on retries: the durable worker owns it.
        return await view(service, conn, row, subject)
    if row["snapshot"].get("procurement"):
        from core.procurement.manual_closure import require_open

        await require_open(conn, subject.tenant, row["id"])
    if row["status"] in TERMINAL or gate["gate_id"] != row["current_gate"]:
        raise ApprovalError(409, "gate_not_current")
    if any(g["status"] != "completed" for g in entries if g["ordinal"] < gate["ordinal"]):
        raise ApprovalError(409, "gate_dependency_incomplete")
    if datetime.now(UTC) >= gate["expires_at"]:
        raise ApprovalError(409, "approval_expired")
    if any((g["decision"] or {}).get("operation_id") == choice.operation_id for g in entries):
        raise ApprovalError(409, "decision_operation_reused")
    from core.graph.workflow import Redactor

    decision = {
        **choice.model_dump(),
        "actor": subject.id,
        "reason": Redactor(choice.reason).clean(choice.reason),
        "payload_hash": digest({"actor": subject.id, "choice": choice.model_dump(mode="json")}),
        "decided_at": datetime.now(UTC).isoformat(),
    }
    credential = None
    if choice.decision == "approve":
        plan = service.cipher.open(row["execution_payload"], row["tenant"], row["id"])
        from core.assets.evidence import frozen_restoration
        from core.assets.workflow import verify_seat_rebind
        from core.tools.grant import GrantError

        if row["snapshot"].get("seat_aftercare"):
            if row["snapshot"]["seat_aftercare"].get("kind") == "refund_stop":
                from core.assets.workflow import verify_seat_stop

                await verify_seat_stop(service, conn, row, plan)
            else:
                await verify_seat_rebind(service, conn, row, plan)
        for step in plan.steps:
            if step.id in gate["contract"]["steps"] and step.operation.endswith("restore_asset"):
                try:
                    await frozen_restoration(
                        conn,
                        service.cipher,
                        row["tenant"],
                        step.model_dump(mode="json")["arguments"],
                        gate["contract"]["resource_bindings"][step.id],
                    )
                except GrantError as exc:
                    raise ApprovalError(exc.status, exc.detail) from exc
        grant = ConstrainedExecutionGrant.issue(
            tenant=row["tenant"],
            request_id=row["id"],
            plan_hash=row["plan_hash"],
            plan=plan,
            approved_by=subject.id,
            authorized_by=row["requester"],
            expires_at=gate["expires_at"],
            approval_subject=subject.model_dump(mode="json"),
            authorization_subject=row["auto_intent"]["subject"],
        )
        grant = grant.model_copy(
            update={
                "purpose": "constrained_execution_v2",
                "plan_version": 2,
                "gate_id": gate["gate_id"],
                "stage_id": gate["gate_id"],
                "contract_digest": gate["contract_digest"],
                "steps": gate["contract"]["steps"],
                "allowed_operations": sorted(
                    {"approval.execute", "execution.run", "recovery.authorize"}
                    | {v["operation"] for v in gate["contract"]["steps"].values()}
                ),
                "resource_bindings": {
                    k: ResourceVersionBinding.model_validate(v)
                    for k, v in gate["contract"]["resource_bindings"].items()
                },
                "quote_bindings": {
                    k: QuoteVersionBinding.model_validate(v)
                    for k, v in gate["contract"].get("quote_bindings", {}).items()
                },
            }
        )
        credential = service.cipher.seal_grant(grant)
    status = "queued" if credential else "rejected"
    async with conn.transaction():
        latest = await (
            await conn.execute(
                "SELECT status,current_gate FROM approval_requests WHERE id=%s FOR UPDATE",
                (row["id"],),
            )
        ).fetchone()
        if latest["status"] in TERMINAL or latest["current_gate"] != gate["gate_id"]:
            raise ApprovalError(409, "gate_not_current")
        await conn.execute(
            "UPDATE approval_gates SET decision=%s,status=%s,credential=%s,issued_at=%s "
            "WHERE request_id=%s AND gate_id=%s",
            (
                Jsonb(decision),
                "approved" if credential else "rejected",
                credential,
                grant.issued_at if credential else None,
                row["id"],
                gate["gate_id"],
            ),
        )
        await conn.execute(
            "UPDATE approval_requests SET status=%s WHERE id=%s", (status, row["id"])
        )
        if credential:
            await queue(conn, row, subject)
        else:
            await queue(conn, row, subject)
        await service.audit.append(
            conn,
            row["tenant"],
            "user:" + subject.id,
            "approval.decide",
            {
                "decision": choice.decision,
                "gate_id": gate["gate_id"],
                "plan_hash": row["plan_hash"],
            },
            request_id=row["id"],
        )
        await event(
            conn,
            row,
            "decision:" + gate["gate_id"],
            status,
            gate_id=gate["gate_id"],
            actor=subject.id,
            decision=choice.decision,
            reason=decision["reason"],
        )
    row["status"] = status
    return await view(service, conn, row, subject)


async def verify_procurement(service, conn, row):
    """Supplier-side pre-flight. The buyer service identity is server-held."""
    from core.procurement import runtime as procurement_runtime

    provider = getattr(service, "settings_provider", None) or getattr(
        getattr(service, "background_jobs", None), "settings_provider", None
    )
    settings = provider() if callable(provider) else None
    if settings is None:
        from apps.api.settings import get_settings

        settings = get_settings()

    async def check(client):
        await procurement_runtime.verify(
            service,
            conn,
            row,
            client=client,
            base_url=settings.mockcorp_url,
            bearer=_service_bearer(service, settings),
        )

    client = _procurement_client(service)
    if client is not None:
        await check(client)
    else:
        import httpx

        async with httpx.AsyncClient() as client:
            await check(client)


def _procurement_client(service):
    """Reuse the worker's supplier client when one is configured (tests, MCP transport)."""
    jobs = getattr(service, "background_jobs", None)
    client = getattr(jobs, "provider_client", None) if jobs is not None else None
    if client is not None:
        return client
    return None


def _service_bearer(service, settings) -> str:
    """Buyer identity for read-only supplier calls during execution.

    It is the same restricted service subject the worker already uses for writes,
    never the requester's personal credential: a departed requester must not block
    the final check, and a requester must not gain read capability through it.
    """
    # BackgroundJobs owns the only sanctioned way to resolve the supplier identity.
    jobs = getattr(service, "background_jobs", None)
    if jobs is not None:
        return jobs.service_bearer()
    token = settings.provider_service_identity.get_secret_value()
    if not token:
        raise ApprovalError(503, "procurement_service_identity_missing")
    return "Bearer " + token


async def verify_runtime(service, conn, row, gate, grant, *, supplier_validation=False):
    from core.access_lifecycle.personnel import verify_runtime as verify_personnel

    await verify_personnel(service, conn, row)
    from core.access_lifecycle.role_recovery import verify as verify_recovery

    await verify_recovery(conn, service, row)
    check_plan(row)
    from core.access_lifecycle.runtime import verify

    await verify(conn, row)
    procurement = row["snapshot"].get("procurement")
    if procurement and procurement.get("refund"):
        from core.procurement.operations import verify_refund_pending_allocations

        await verify_refund_pending_allocations(conn, service, row)
    procurement_confirmation = bool(
        procurement
        and gate["gate_id"] == "procurement"
        and any(g["gate_id"] == "finance" for g in await gates(conn, row["id"]))
    )
    if (
        row["snapshot"].get("procurement")
        and gate["gate_id"] in {"procurement", "finance"}
        and not supplier_validation
        and not procurement_confirmation
    ):
        await verify_procurement(service, conn, row)
    if (
        row["status"] in TERMINAL
        or row["current_gate"] != grant.gate_id
        or gate["revoked_at"]
        or gate["status"] not in {"approved", "running"}
        or grant.is_expired()
        or gate["expires_at"] <= datetime.now(UTC)
        or row["expires_at"] <= datetime.now(UTC)
    ):
        raise ApprovalError(403, "stage_authorization_inactive")
    if (
        digest(gate["contract"]) != gate["contract_digest"]
        or grant.purpose != "constrained_execution_v2"
        or grant.plan_version != 2
        or grant.contract_digest != gate["contract_digest"]
        or grant.steps != gate["contract"]["steps"]
        or not {s["operation"] for s in gate["contract"]["steps"].values()}.issubset(
            set(grant.allowed_operations)
        )
        or {k: v.model_dump(mode="json") for k, v in grant.resource_bindings.items()}
        != gate["contract"]["resource_bindings"]
        or {k: v.model_dump(mode="json") for k, v in grant.quote_bindings.items()}
        != gate["contract"]["quote_bindings"]
        or grant.stage_id != gate["gate_id"]
        or grant.gate_id != gate["gate_id"]
        or grant.plan_hash != row["plan_hash"]
        or gate["contract"]["plan_hash"] != row["plan_hash"]
        or grant.tenant != row["tenant"]
        or grant.request_id != row["id"]
        or grant.approved_by != (gate["decision"] or {}).get("actor")
        or (gate["decision"] or {}).get("decision") != "approve"
        or (gate["decision"] or {}).get("plan_hash") != row["plan_hash"]
        or (gate["decision"] or {}).get("gate_id") != gate["gate_id"]
        or grant.authorized_by != row["requester"]
        or datetime.fromisoformat(grant.expires_at) != gate["expires_at"]
        or datetime.fromisoformat(grant.issued_at) != gate["issued_at"]
    ):
        raise ApprovalError(403, "stage_grant_binding_mismatch")
    try:
        stored = service.cipher.open_grant(
            gate["credential"],
            tenant=row["tenant"],
            request_id=row["id"],
            plan_hash=row["plan_hash"],
        )
    except ValueError as exc:
        raise ApprovalError(403, "stage_grant_invalid_or_expired") from exc
    if stored != grant:
        raise ApprovalError(403, "stage_grant_changed")
    for actor, expected in (
        (grant.approved_by, grant.approval_subject),
        (grant.authorized_by, grant.authorization_subject),
    ):
        current = service.current_subject(actor, row["tenant"])
        if current is None or current.model_dump(mode="json") != expected or not current.active:
            raise ApprovalError(403, "execution_authority_changed")
        await ensure_active_member(conn, current)
    requester = service.current_subject(row["requester"], row["tenant"])
    await service.require(requester, "approval.create", row["id"])
    await service.validate_request_facts(requester, row["snapshot"]["facts"], conn=conn)
    if row["snapshot"].get("onboarding_p5"):
        await verify_onboarding_runtime(service, conn, row, requester)
    await require_gate(
        service,
        conn,
        row,
        gate,
        service.current_subject(grant.approved_by, row["tenant"]),
        replay=True,
    )
    if row["snapshot"].get("seat_aftercare"):
        from core.assets.workflow import verify_seat_rebind

        plan = service.cipher.open(row["execution_payload"], row["tenant"], row["id"])
        step = plan.steps[0]
        from core.tools.execution import idempotency_key

        key = idempotency_key(row["tenant"], row["id"], row["plan_hash"], step, step.arguments)
        committed = await (
            await conn.execute(
                "SELECT 1 FROM mockcorp_asset_effects e JOIN mockcorp_receipts r "
                "ON r.tenant=e.tenant AND r.key=e.receipt_key "
                "WHERE e.tenant=%s AND e.request_id=%s AND e.receipt_key=%s AND e.operation=%s "
                "AND r.status_code=200 AND r.response->'dry_run'='false'::jsonb",
                (row["tenant"], row["id"], key, step.operation),
            )
        ).fetchone()
        if row["snapshot"]["seat_aftercare"].get("kind") == "refund_stop":
            from core.assets.workflow import verify_seat_stop

            await verify_seat_stop(service, conn, row, plan, committed=bool(committed))
        else:
            await verify_seat_rebind(service, conn, row, plan, committed=bool(committed))
    if row["snapshot"].get("procurement"):
        from core.procurement.delivery import verify_assignments
        from core.procurement.revisions import verify as verify_revision

        await verify_revision(conn, service, row)
        await verify_assignments(conn, row)
        if row["snapshot"]["procurement"].get("source_demand"):
            from core.procurement.onboarding import verify_demand

            await verify_demand(service, conn, row)
        for prior in await gates(conn, row["id"]):
            if prior["ordinal"] >= gate["ordinal"]:
                continue
            signer = service.current_subject((prior["decision"] or {}).get("actor"), row["tenant"])
            if (
                not signer
                or prior["status"] != "completed"
                or prior["revoked_at"]
                or not prior["decision"]
                or prior["decision"].get("decision") != "approve"
            ):
                raise ApprovalError(403, "procurement_required_approval_inactive")
            await require_gate(service, conn, row, prior, signer, replay=True)


async def verify_onboarding_runtime(service, conn, row, requester):
    from core.graph.onboarding_p5 import _can_request_for

    context = row["snapshot"]["onboarding_p5"]
    if context.get("continuation"):
        from core.graph.onboarding_continuation import source

        proof = context["continuation"]
        original = await source(
            conn, service.cipher, requester, proof["correction_id"], result_id=row["id"]
        )
        if original["proof"] != proof:
            raise ApprovalError(409, "onboarding_continuation_evidence_changed")
    requester_member = await ensure_active_member(conn, requester)
    if not requester_member:
        raise ApprovalError(403, "onboarding_requester_membership_required")
    for item in context["hr_records"]:
        record = await (
            await conn.execute(
                "SELECT h.version,h.status,m.department_id,m.manager_id,m.active,"
                "h.person_id,h.username,h.employment_start,h.employment_end,"
                "h.confirmed_by,h.confirmed_at,h.job_role FROM hr_personnel_records h "
                "JOIN org_members m ON m.tenant=h.tenant AND m.id=h.person_id "
                "WHERE h.tenant=%s AND h.person_id=%s",
                (row["tenant"], item["person_id"]),
            )
        ).fetchone()
        if (
            not record
            or record["version"] != item["version"]
            or record["status"] != "confirmed"
            or record["username"] != item["username"]
            or record["employment_start"].isoformat() != item["employment_start"]
            or record["employment_end"].isoformat() != item["employment_end"]
            or record["confirmed_by"] != item["confirmed_by"]
            or not record["confirmed_at"]
            or record["confirmed_at"] != datetime.fromisoformat(item["confirmed_at"])
            or record["job_role"] != context["job_role"]
            or record["manager_id"] != item["manager_id"]
            or not record["active"]
            or record["department_id"] != context["department_id"]
            or not await _can_request_for(conn, requester, record)
        ):
            raise ApprovalError(409, "onboarding_hr_authority_changed")
        confirmer = service.current_subject(item["confirmed_by"], row["tenant"])
        if not confirmer or not confirmer.has_role("hr"):
            raise ApprovalError(409, "onboarding_hr_confirmation_revoked")
        if not await ensure_active_member(conn, confirmer):
            raise ApprovalError(409, "onboarding_hr_confirmation_revoked")
        if context["department_id"] not in await managed_departments_for(conn, confirmer):
            raise ApprovalError(409, "onboarding_hr_confirmation_revoked")
    template = await (
        await conn.execute(
            "SELECT version,active,repo_id,project_id,email_domain,permission "
            "FROM onboarding_templates WHERE tenant=%s "
            "AND department_id=%s AND job_role=%s",
            (row["tenant"], context["department_id"], context["job_role"]),
        )
    ).fetchone()
    if not template or not template["active"] or template["version"] != context["template_version"]:
        raise ApprovalError(409, "onboarding_template_changed")
    facts = row["snapshot"].get("facts") or {}
    if any(
        template[key] != facts.get(fact)
        for key, fact in (
            ("repo_id", "repo_id"),
            ("project_id", "project_id"),
            ("email_domain", "email_domain"),
            ("permission", "permission"),
        )
    ):
        raise ApprovalError(409, "onboarding_template_changed")
    for resource in context["resource_versions"]:
        revision = await (
            await conn.execute(
                "SELECT generation,version,deleted FROM mockcorp_resource_versions "
                "WHERE tenant=%s AND collection=%s AND resource_id=%s",
                (row["tenant"], resource["collection"], resource["resource_id"]),
            )
        ).fetchone()
        if not revision or revision != {
            k: resource[k] for k in ("generation", "version", "deleted")
        }:
            raise ApprovalError(409, "onboarding_template_resource_changed")
    if datetime.fromisoformat(context["effective_at"]) > datetime.now(UTC):
        raise ApprovalError(409, "onboarding_not_effective")
    if datetime.fromisoformat(context["access_expires_at"]) <= datetime.now(UTC):
        raise ApprovalError(409, "onboarding_temporary_access_expired")


async def stop(conn, row, status, reason):
    async with conn.transaction():
        latest = await (
            await conn.execute(
                "SELECT status FROM approval_requests WHERE id=%s FOR UPDATE", (row["id"],)
            )
        ).fetchone()
        if latest["status"] in {"cancelled", "rejected", "expired", "succeeded"}:
            status = latest["status"]
        await conn.execute(
            "UPDATE approval_requests SET status=%s WHERE id=%s", (status, row["id"])
        )
        await conn.execute(
            "UPDATE background_jobs SET status='blocked',last_error=%s,updated_at=now() "
            "WHERE request_id=%s",
            (reason, row["id"]),
        )
        await conn.execute(
            "UPDATE approval_gates SET status=%s WHERE request_id=%s AND gate_id=%s "
            "AND status!='completed'",
            ("expired" if status == "expired" else "blocked", row["id"], row["current_gate"]),
        )
        await conn.execute(
            "UPDATE execution_runs SET journal=jsonb_set(journal,'{status}',to_jsonb(%s::text)),"
            "updated_at=now() WHERE request_id=%s",
            (status, row["id"]),
        )
        await event(
            conn,
            row,
            "stop:" + status + ":" + reason,
            status,
            gate_id=row["current_gate"],
            reason=reason,
        )
    row["status"] = status


async def persist_onboarding_effects(conn, row, context, plan, grant, *, service=None):
    from core.graph.onboarding_p5 import persist_effects

    await persist_effects(conn, row, context, plan, grant, service=service)


async def run(jobs, conn, graph, row):
    """Called by BackgroundJobs under its existing request advisory lock."""
    service = jobs.approvals
    from core.procurement.manual_closure import CLOSED, load_manual_closure
    from core.procurement.receipt_evidence import allocation_checks, ambiguous
    from core.tools.execution import ALLOCATION_OUTCOME_UNKNOWN, is_allocation_bind

    if row["snapshot"].get("procurement") and await load_manual_closure(
        conn, row["tenant"], row["id"]
    ):
        await conn.execute(
            "UPDATE background_jobs SET status='blocked',last_error=%s,updated_at=now() "
            "WHERE request_id=%s AND status IN ('waiting','queued','running')",
            (CLOSED, row["id"]),
        )
        return

    try:
        entries = await gates(conn, row["id"])
        gate = next((g for g in entries if g["gate_id"] == row["current_gate"]), None)
        if gate is None:
            if row["status"] == "succeeded":
                await sync_graph(service, conn, graph, row)
            await conn.execute(
                "UPDATE background_jobs SET status='completed',updated_at=now() WHERE "
                "request_id=%s",
                (row["id"],),
            )
            return
        saved = await (
            await conn.execute(
                "SELECT journal FROM execution_runs WHERE request_id=%s", (row["id"],)
            )
        ).fetchone()
        journal = saved["journal"] if saved else None
        if journal and any(
            is_allocation_bind(row, entry.get("operation")) and ambiguous(entry)
            for entry in journal["steps"]
        ):
            # Settlement is append-only. Even if supplier evidence later changes,
            # a settled or fenced batch must never resume the original write.
            from core.procurement.delivery import persist_effects

            async with conn.transaction():
                latest = await (
                    await conn.execute(
                        "SELECT status FROM approval_requests WHERE id=%s FOR UPDATE",
                        (row["id"],),
                    )
                ).fetchone()
                if await allocation_checks(conn, row):
                    await conn.execute(
                        "UPDATE background_jobs SET status='completed',updated_at=now() "
                        "WHERE request_id=%s",
                        (row["id"],),
                    )
                    return
                await persist_effects(conn, row, journal)
                if latest["status"] in TERMINAL:
                    changed = await conn.execute(
                        "UPDATE background_jobs SET status='blocked',last_error=%s,"
                        "updated_at=now() WHERE request_id=%s "
                        "AND (status!='blocked' OR last_error IS DISTINCT FROM %s)",
                        (ALLOCATION_OUTCOME_UNKNOWN, row["id"], ALLOCATION_OUTCOME_UNKNOWN),
                    )
                    if changed.rowcount:
                        await event(
                            conn,
                            row,
                            "stop:blocked:" + ALLOCATION_OUTCOME_UNKNOWN,
                            "blocked",
                            gate_id=row["current_gate"],
                            reason=ALLOCATION_OUTCOME_UNKNOWN,
                        )
                else:
                    await stop(conn, row, "blocked", ALLOCATION_OUTCOME_UNKNOWN)
                    changed = None
                if changed is None or changed.rowcount:
                    await service.audit.append(
                        conn,
                        row["tenant"],
                        "svc:workflow",
                        "procurement.allocation_parked",
                        {"request_id": row["id"], "reason": ALLOCATION_OUTCOME_UNKNOWN},
                        request_id=row["id"],
                    )
            return
        grant = None
        executor = None
        subject = service.current_subject(row["requester"], row["tenant"])
        if gate["credential"]:
            from core.policy.opa_client import PolicySubject

            grant = ConstrainedExecutionGrant.model_validate_json(
                service.cipher.fernet.decrypt(gate["credential"].encode())
            )
            plan = service.cipher.open(row["execution_payload"], row["tenant"], row["id"])
            if digest(plan.model_dump(mode="json", exclude_unset=True)) != row["snapshot"].get(
                "execution_plan_hash"
            ):
                raise ApprovalError(409, "execution_plan_changed")
            executor = jobs._executor_for_session(
                subject
                or PolicySubject(id="svc:workflow", role="system_executor", tenant=row["tenant"]),
                "",
                gate["expires_at"],
                request_id=row["id"],
                approved_by=grant.approved_by,
                guard_identity=False,
                mcp_required=(
                    row["snapshot"].get("asset_mode") == "asset_operations_v1"
                    or bool(row["snapshot"].get("onboarding_p5"))
                ),
            )
            executor.grant = grant
            executor.gateway.bind(grant, plan, journal)
            # Read authority survives expiration/revocation solely to acknowledge committed effects.
            if journal:
                for entry in journal["steps"]:
                    if not entry.get("outcome_unknown") or entry["step_id"] not in grant.steps:
                        continue
                    step = next(s for s in plan.steps if s.id == entry["step_id"])
                    receipt = await executor.gateway.receipt(step, entry["key"])
                    if receipt.status == "succeeded":
                        entry.update(
                            status="succeeded",
                            result={"id": receipt.result_id},
                            outcome_unknown=False,
                        )
                        await executor.save(conn, journal)
                    elif receipt.code == "receipt_missing":
                        entry["outcome_unknown"] = False
                        await executor.save(conn, journal)
                    else:
                        raise ApprovalError(503, "stage_receipt_unconfirmed")
            if journal and row["snapshot"].get("onboarding_p5"):
                # A crash can leave committed effects unpublished, including when
                # cancellation/expiry now forbids further writes. Receipt-proved
                # mappings and expiry records are facts, not renewed write consent.
                await persist_onboarding_effects(
                    conn, row, row["snapshot"]["onboarding_p5"], plan, grant, service=service
                )
            if journal and row["snapshot"].get("procurement"):
                from core.procurement.delivery import persist_effects

                await persist_effects(conn, row, journal)
        row = await (
            await conn.execute("SELECT * FROM approval_requests WHERE id=%s", (row["id"],))
        ).fetchone()
        if row["status"] in TERMINAL:
            if row["status"] == "rejected":
                await sync_graph(service, conn, graph, row)
            await conn.execute(
                "UPDATE background_jobs SET status='completed',updated_at=now() WHERE "
                "request_id=%s",
                (row["id"],),
            )
            return
        if subject is None:
            raise ApprovalError(403, "auto_requester_revoked")
        if row["snapshot"].get("procurement"):
            from core.procurement.runtime import recheck_rules

            await recheck_rules(service, conn, row)
            entries = await gates(conn, row["id"])
        onboarding = row["snapshot"].get("onboarding_p5") or {}
        effective_at = onboarding.get("effective_at")
        if gate["decision"] and gate["decision"]["decision"] == "approve" and effective_at:
            due = datetime.fromisoformat(effective_at)
            if due > datetime.now(UTC):
                async with conn.transaction():
                    await conn.execute(
                        "UPDATE approval_requests SET status='queued' WHERE id=%s",
                        (row["id"],),
                    )
                    await conn.execute(
                        "UPDATE background_jobs SET status='waiting',due_at=%s,"
                        "last_error='onboarding_effective_at_pending',updated_at=now() "
                        "WHERE request_id=%s",
                        (due, row["id"]),
                    )
                    await event(
                        conn,
                        row,
                        "effective_wait:" + gate["gate_id"],
                        "waiting_effective_at",
                        gate_id=gate["gate_id"],
                        effective_at=effective_at,
                    )
                row["status"] = "queued"
                return
        if min(gate["expires_at"], row["expires_at"]) <= datetime.now(UTC):
            await stop(conn, row, "expired", "stage_expired")
            return
        checkpoint = await sync_graph(service, conn, graph, row)
        if gate["decision"] is None:
            await waiting(service, conn, row, gate, park_job=True)
            return
        if gate["decision"]["decision"] == "reject":
            return
        if checkpoint.next != ("stage_" + gate["gate_id"],):
            raise ApprovalError(409, "stage_checkpoint_inconsistent")
        await verify_runtime(service, conn, row, gate, grant)
        if journal:
            journal["status"] = "running"
        async with conn.transaction():
            latest = await (
                await conn.execute(
                    "SELECT status FROM approval_requests WHERE id=%s FOR UPDATE", (row["id"],)
                )
            ).fetchone()
            if latest["status"] in TERMINAL:
                return
            await conn.execute(
                "UPDATE approval_requests SET status='running' WHERE id=%s", (row["id"],)
            )
            await conn.execute(
                "UPDATE approval_gates SET status='running' WHERE request_id=%s AND gate_id=%s",
                (row["id"], gate["gate_id"]),
            )
            await conn.execute(
                "UPDATE background_jobs SET status='running',runs=runs+1,updated_at=now() "
                "WHERE request_id=%s",
                (row["id"],),
            )
            await event(
                conn, row, "stage_start:" + gate["gate_id"], "running", gate_id=gate["gate_id"]
            )
        row["status"] = "running"
        result = (
            {"status": "stage_completed"}
            if gate["contract"].get("confirmation_only")
            or (
                row["snapshot"].get("procurement")
                and gate["gate_id"] == "procurement"
                and any(g["gate_id"] == "finance" for g in entries)
            )
            else await executor.run_prepared(conn, row, plan, journal, subject)
        )
        if onboarding:
            # Partial success is an actual effect too. Publish its trusted person
            # mapping before a stopped run can enter receipt-scoped P4 rollback.
            await persist_onboarding_effects(conn, row, onboarding, plan, grant, service=service)
        if row["snapshot"].get("procurement"):
            from core.procurement.delivery import persist_effects

            await persist_effects(conn, row, result)
        if result["status"] == "retry_waiting":
            await jobs.finish(conn, row["id"], result)
            return
        if result["status"] not in {"succeeded", "stage_completed"}:
            failed = next(
                (s for s in result.get("steps", []) if s["step_id"] == result.get("failed_step")),
                {},
            )
            reason = failed.get("code") or "stage_execution_failed"
            if reason == ALLOCATION_OUTCOME_UNKNOWN:
                async with conn.transaction():
                    await stop(conn, row, "blocked", reason)
                    await service.audit.append(
                        conn,
                        row["tenant"],
                        "svc:workflow",
                        "procurement.allocation_parked",
                        {"request_id": row["id"], "reason": reason},
                        request_id=row["id"],
                    )
            else:
                await stop(conn, row, "blocked", reason)
            return
        async with conn.transaction():
            latest = await (
                await conn.execute(
                    "SELECT status FROM approval_requests WHERE id=%s FOR UPDATE", (row["id"],)
                )
            ).fetchone()
            await conn.execute(
                "UPDATE approval_gates SET status='completed' WHERE request_id=%s AND gate_id=%s",
                (row["id"], gate["gate_id"]),
            )
            await event(
                conn, row, "stage_done:" + gate["gate_id"], "completed", gate_id=gate["gate_id"]
            )
            if latest["status"] in TERMINAL:
                await conn.execute(
                    "UPDATE background_jobs SET status='completed',updated_at=now() WHERE "
                    "request_id=%s",
                    (row["id"],),
                )
                return
            next_gate = next((g for g in entries if g["ordinal"] == gate["ordinal"] + 1), None)
            if not next_gate and row["snapshot"].get("procurement"):
                from core.procurement.delivery import summary

                if summary(row, result)["status"] != "delivered":
                    await stop(
                        conn,
                        row,
                        "blocked",
                        "procurement_purchased_unassigned_requester_finance_followup",
                    )
                    return
            await conn.execute(
                "UPDATE approval_requests SET status=%s,current_gate=%s WHERE id=%s",
                (
                    "awaiting_approval" if next_gate else "succeeded",
                    next_gate["gate_id"] if next_gate else None,
                    row["id"],
                ),
            )
            await conn.execute(
                "UPDATE background_jobs SET status='queued',due_at=now(),updated_at=now() "
                "WHERE request_id=%s",
                (row["id"],),
            )
            if not next_gate:
                from core.access_lifecycle.runtime import complete

                await complete(conn, row, cipher=service.cipher)
                await event(conn, row, "completed", "succeeded")
        row.update(
            status="awaiting_approval" if next_gate else "succeeded",
            current_gate=next_gate["gate_id"] if next_gate else None,
        )
        await sync_graph(service, conn, graph, row)
        if next_gate:
            await waiting(service, conn, row, next_gate, park_job=True)
        else:
            await conn.execute(
                "UPDATE background_jobs SET status='completed',updated_at=now() "
                "WHERE request_id=%s",
                (row["id"],),
            )
    except (ApprovalError, ValueError, InvalidToken, GrantError) as exc:
        error = (
            exc
            if isinstance(exc, ApprovalError)
            else ApprovalError(
                exc.status if isinstance(exc, GrantError) else 403,
                exc.detail if isinstance(exc, GrantError) else "stage_grant_invalid_or_expired",
            )
        )
        if error.status == 503:
            async with conn.transaction():
                await conn.execute(
                    "SELECT id FROM approval_requests WHERE id=%s FOR UPDATE", (row["id"],)
                )
                await jobs.failed(conn, row["id"], error)
                job = await (
                    await conn.execute(
                        "SELECT status FROM background_jobs WHERE request_id=%s", (row["id"],)
                    )
                ).fetchone()
                if job["status"] == "blocked":
                    # Exhausting infrastructure retries is also a durable business
                    # stop; leave unknown effects intact for explicit reconciliation.
                    await stop(conn, row, "blocked", error.detail)
        else:
            await stop(conn, row, "blocked", error.detail)
