"""Independent HTTP provider validation of the persisted, approved execution scope."""

import asyncio
from datetime import UTC, datetime

import httpx
from psycopg.rows import dict_row

from core.graph.contracts import Ref
from core.policy.opa_client import (
    OPADecision,
    PolicyContext,
    PolicyDecision,
    PolicyQuery,
    PolicyResource,
)
from core.tools.grant import GrantError, arguments_digest
from core.tools.payload import PlanCipher, _plain


class _ReadCursor:
    def __init__(self, cursor):
        self.cursor = cursor

    async def fetchone(self):
        return self.cursor.fetchone()

    async def fetchall(self):
        return self.cursor.fetchall()


class _ReadConnection:
    """Reuse application authorization rules over the supplier's read transaction.

    Supplier routes run in a synchronous HTTP worker. No second database, role
    rules or async PostgreSQL event loop is introduced by this adapter.
    """

    def __init__(self, conn):
        self.conn = conn

    async def execute(self, query, params=None):
        return _ReadCursor(self.conn.cursor(row_factory=dict_row).execute(query, params))


class _CurrentPolicy:
    def __init__(self, settings, client):
        self.settings = settings
        self.client = client

    async def authorize(self, query):
        # This adapter runs only inside the supplier's synchronous HTTP worker.
        return self._authorize(query)

    def _authorize(self, query):
        try:
            response = self.client.post(
                self.settings.opa_url + "/v1/data/caseflow/authz/decision",
                json={"input": query.to_opa_input()},
                timeout=self.settings.opa_timeout_s,
            )
            response.raise_for_status()
            decision = OPADecision.model_validate(response.json()["result"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise GrantError(503, "provider_policy_unavailable") from exc
        return PolicyDecision(**decision.model_dump(exclude_none=True))


async def _check_current_authorities(conn, settings, row, grant, policy):
    from apps.api.auth import subject_from_credential

    from core.graph.approval_service import ApprovalError, ApprovalService

    approvals = ApprovalService(
        settings.database_url,
        policy,
        approvers_provider=lambda: [
            subject_from_credential(item).model_dump(mode="json")
            for item in settings.auth_credentials
        ],
    )
    reader = _ReadConnection(conn)
    try:
        approver = approvals.current_subject(grant.approved_by, grant.tenant)
        authorizer = approvals.current_subject(grant.authorized_by, grant.tenant)
        if approver is None or authorizer is None:
            raise GrantError(403, "provider_authority_revoked")
        await approvals.readable(row, approver, conn=reader)
        context = await approvals._decision_context(reader, row, approver, replay=True)
        await approvals.require(approver, "approval.decide", row["id"], context=context)
        await approvals.readable(row, authorizer, conn=reader)
        await approvals.require(authorizer, "approval.execute", row["id"])
    except ApprovalError as exc:
        raise GrantError(403, "provider_authority_revoked") from exc


def validate_provider_call(store, settings, subject, call, operation, payload, key):
    if call.plan_version == 2:
        from core.tools.stage_provider import validate_stage_call

        return validate_stage_call(store, settings, subject, call, operation, payload, key)
    from apps.api.auth import subject_from_credential
    from apps.mockcorp.preview import SCHEMAS

    from core.graph.approval_service import digest
    from core.tools.compensation import UNDO_ACTIONS, compensation_key
    from core.tools.execution import idempotency_key

    with (
        httpx.Client(timeout=settings.opa_timeout_s, trust_env=False) as policy_client,
        store._connect() as conn,
        conn.cursor(row_factory=dict_row) as cursor,
    ):
        cursor.execute(
            "SELECT g.*,a.id,a.snapshot,a.decision,a.execution_payload,a.requester "
            "FROM execution_authorizations g JOIN approval_requests a ON a.id=g.request_id "
            "WHERE g.request_id=%s AND g.tenant=%s",
            (call.request_id, subject.tenant),
        )
        row = cursor.fetchone()
        if (
            not row
            or row["revoked_at"]
            or row["expires_at"] <= datetime.now(UTC)
            or call.parent_request_id != call.request_id
            or call.plan_hash != row["plan_hash"]
            or digest(row["snapshot"]) != row["plan_hash"]
            or (row["decision"] or {}).get("decision") != "approve"
            or row["decision"].get("plan_hash") != call.plan_hash
            or row["approved_by"] != call.approved_by
        ):
            raise GrantError(403, "provider_execution_grant_invalid")
        cursor.execute(
            "SELECT workflow_version FROM approval_requests WHERE id=%s", (call.request_id,)
        )
        if cursor.fetchone()["workflow_version"] != 1:
            raise GrantError(403, "legacy_grant_cannot_execute_stage_workflow")
        try:
            cipher = PlanCipher(settings.execution_encryption_key.get_secret_value())
            grant = cipher.open_grant(
                row["credential"],
                tenant=subject.tenant,
                request_id=call.request_id,
                plan_hash=call.plan_hash,
            )
            plan = cipher.open(row["execution_payload"], subject.tenant, call.request_id)
        except ValueError as exc:
            raise GrantError(403, "provider_execution_grant_invalid") from exc
        if (
            call.policy_version != grant.policy_version
            or call.expires_at > row["expires_at"].timestamp()
            or grant.approved_by != row["decision"].get("actor")
            or datetime.fromisoformat(grant.expires_at) != row["expires_at"]
            or datetime.fromisoformat(grant.issued_at) != row["issued_at"]
            or digest(plan.model_dump(mode="json", exclude_unset=True))
            != row["snapshot"].get("execution_plan_hash")
        ):
            raise GrantError(403, "provider_execution_grant_binding_mismatch")
        for actor, expected in (
            (grant.approved_by, grant.approval_subject),
            (grant.authorized_by, grant.authorization_subject),
        ):
            identities = [
                item
                for item in settings.auth_credentials
                if item.user_id == actor and item.tenant == subject.tenant and item.active
            ]
            if not any(
                subject_from_credential(item).model_dump(mode="json") == expected
                for item in identities
            ):
                raise GrantError(403, "provider_authority_revoked")
        cursor.execute(
            "SELECT id FROM org_members WHERE tenant=%s AND id=ANY(%s) AND NOT active",
            (subject.tenant, [row["requester"], grant.approved_by, grant.authorized_by]),
        )
        if cursor.fetchone():
            raise GrantError(403, "subject_inactive")
        policy = _CurrentPolicy(settings, policy_client)
        asyncio.run(_check_current_authorities(conn, settings, row, grant, policy))
        cursor.execute("SELECT journal FROM execution_runs WHERE request_id=%s", (call.request_id,))
        saved = cursor.fetchone()
        journal = saved["journal"] if saved else {}
        step = next((s for s in plan.steps if s.id == call.step_id), None)
        entry = next((s for s in journal.get("steps", []) if s["step_id"] == call.step_id), None)
        if step is None or entry is None:
            raise GrantError(403, "provider_step_not_authorized")
        scope = grant.steps.get(step.id) or {}
        if scope.get("operation") != step.operation or scope.get(
            "arguments_digest"
        ) != arguments_digest(step.operation, {k: _plain(v) for k, v in step.arguments.items()}):
            raise GrantError(403, "provider_step_not_authorized")
        if operation == "saga.compensate":
            undo = next(
                (
                    s
                    for s in journal.get("saga", {}).get("steps", [])
                    if s["step_id"] == call.step_id
                ),
                None,
            )
            if (
                not undo
                or entry["status"] not in {"succeeded", "partial_success"}
                or entry.get("outcome_unknown")
                or payload.get("source_key") != entry.get("key")
                or payload.get("operation") != step.operation
                or key != compensation_key(entry["key"])
                or key != undo["key"]
            ):
                raise GrantError(403, "provider_compensation_source_invalid")
            action = UNDO_ACTIONS.get(step.operation)
        else:
            if operation != step.operation:
                raise GrantError(403, "provider_step_operation_mismatch")
            results = {
                s["step_id"]: s["result"] for s in journal["steps"] if s["status"] == "succeeded"
            }
            try:
                resolved = {
                    k: results[v.step][v.field] if isinstance(v, Ref) else v
                    for k, v in step.arguments.items()
                }
                expected = SCHEMAS[operation].model_validate(resolved).model_dump(mode="json")
            except (KeyError, ValueError, TypeError) as exc:
                raise GrantError(403, "provider_step_arguments_invalid") from exc
            if arguments_digest(operation, expected) != arguments_digest(operation, payload):
                raise GrantError(403, "provider_step_arguments_mismatch")
            if (
                key
                != idempotency_key(subject.tenant, call.request_id, call.plan_hash, step, expected)
                or entry.get("key") != key
            ):
                raise GrantError(403, "provider_step_key_mismatch")
            action = operation
        query = PolicyQuery(
            subject=grant.to_service_subject(),
            action=action,
            resource=PolicyResource(type=step.operation.split(".")[0]),
            context=PolicyContext(
                plan_hash=grant.plan_hash,
                service_grant=grant.to_opa_grant(),
                compensation_source_step_id=step.id if operation == "saga.compensate" else None,
                compensation_source_key=payload.get("source_key")
                if operation == "saga.compensate"
                else None,
            ),
        )
        decision = asyncio.run(policy.authorize(query))
        if not decision.allow:
            raise GrantError(403, "provider_policy_denied")
