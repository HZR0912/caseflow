"""Short-lived, purpose-bound read authorization for server-generated previews."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Literal

from pydantic import Field

from core.errors import ApprovalError
from core.graph.contracts import Plan, Ref, StrictModel
from core.memory.organization import ensure_active_member, managed_departments_for
from core.policy.opa_client import PolicyContext, PolicyQuery, PolicyResource
from core.tools.grant import GrantError, arguments_digest

PURPOSE = "preview_read_v1"
HEADER = "X-Caseflow-Preview-Authorization"
TTL_SECONDS = 120


def digest(value) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def step_bindings(plan):
    return {
        step.id: {
            "operation": step.operation,
            "arguments_digest": arguments_digest(
                step.operation, step.model_dump(mode="json")["arguments"]
            ),
        }
        for step in plan.steps
    }


class PreviewScope(StrictModel):
    department_id: str = Field(min_length=1)
    repos: list[str]
    projects: list[str]
    ticket_ids: list[str]
    financial_feedback: bool
    onboarding_correction_id: str | None = None
    retained_user_ids: list[str] = Field(default_factory=list)
    retained_mailbox_ids: list[str] = Field(default_factory=list)
    retained_order_ids: list[str] = Field(default_factory=list)
    procurement: bool = Field(default=False, exclude_if=lambda value: not value)


class PreviewAuthorization(StrictModel):
    purpose: Literal["preview_read_v1"] = PURPOSE
    tenant: str
    subject_digest: str
    plan_digest: str
    steps: dict[str, dict[str, str]]
    scope: PreviewScope
    issued_at: float = Field(allow_inf_nan=False)
    expires_at: float = Field(allow_inf_nan=False)


class PreviewSigner:
    def __init__(self, secret: str):
        self.secret = secret

    def key(self):
        if not self.secret:
            raise GrantError(503, "preview_secret_not_configured")
        return hmac.digest(self.secret.encode(), PURPOSE.encode(), "sha256")

    def sign(self, grant: PreviewAuthorization) -> str:
        body = canonical(grant.model_dump(mode="json"))
        return (
            base64.urlsafe_b64encode(body).decode()
            + "."
            + hmac.new(self.key(), body, hashlib.sha256).hexdigest()
        )

    def verify(self, token: str, subject, plan: Plan) -> PreviewAuthorization:
        if not token:
            raise GrantError(403, "preview_authorization_required")
        try:
            if len(token) > 32768:
                raise ValueError("oversize")
            payload, signature = token.split(".")
            body = base64.b64decode(payload, altchars=b"-_", validate=True)
            expected = hmac.new(self.key(), body, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(signature, expected):
                raise ValueError("signature")
            grant = PreviewAuthorization.model_validate_json(body)
        except ValueError as exc:
            raise GrantError(403, "preview_authorization_invalid") from exc
        now = time.time()
        if (
            grant.issued_at > now
            or grant.expires_at <= now
            or not 0 < grant.expires_at - grant.issued_at <= TTL_SECONDS
        ):
            raise GrantError(403, "preview_authorization_expired")
        if (
            grant.tenant != subject.tenant
            or grant.subject_digest != digest(subject.model_dump(mode="json"))
            or grant.plan_digest != digest(plan.model_dump(mode="json"))
            or grant.steps != step_bindings(plan)
        ):
            raise GrantError(403, "preview_authorization_binding_mismatch")
        return grant


async def checked_scope(
    conn,
    policy,
    subject,
    plan,
    department,
    assignment_project=None,
    *,
    onboarding_correction_id=None,
    cipher=None,
    procurement=False,
):
    """Only directory/OPA/schema reads here; no supplier business-state reads."""
    from apps.mockcorp.preview import SCHEMAS

    try:
        member = await ensure_active_member(conn, subject)
        if not member:
            raise GrantError(403, "preview_scope_forbidden")
        department = department or member["department_id"]
        allowed = (
            await managed_departments_for(conn, subject)
            if subject.has_role("team_lead", "hr", "finance", "security_admin", "admin")
            else [member["department_id"]]
        )
        dept = await (
            await conn.execute(
                "SELECT id FROM org_departments WHERE tenant=%s AND id=%s AND active",
                (subject.tenant, department),
            )
        ).fetchone()
        if not dept or department not in allowed:
            raise GrantError(403, "preview_scope_forbidden")
    except ApprovalError as exc:
        raise GrantError(403, "preview_scope_forbidden") from exc

    context = PolicyContext(
        requester_id=subject.id,
        target_department=department,
        managed_departments=allowed,
        plan_hash=digest(plan.model_dump(mode="json")),
    )

    async def decision(action, *, plan_mode=False):
        query = PolicyQuery(
            subject=subject,
            action=action,
            resource=PolicyResource(type="plan", department_id=department),
            context=context.model_copy(update={"plan_mode": plan_mode}),
        )
        result = await policy.authorize(query)
        if result.degraded:
            raise GrantError(503, "preview_policy_unavailable")
        return result.allow

    if not await decision("preview.authorize"):
        raise GrantError(403, "preview_policy_denied")
    retained_users = set()
    retained_mailboxes = []
    retained_orders = set()
    if procurement:
        from core.procurement.preview import procurement_scope

        retained_users, retained_orders = await procurement_scope(conn, subject, plan, department)
    if onboarding_correction_id:
        from core.graph.onboarding_continuation import source

        if cipher is None:
            raise GrantError(403, "preview_scope_forbidden")
        try:
            original = await source(conn, cipher, subject, onboarding_correction_id)
        except ApprovalError as exc:
            raise GrantError(exc.status, exc.detail) from exc
        retained_users = set(original["proof"]["users"].values())
        retained_mailboxes = original["proof"]["mailboxes"]
        retained_orders = {
            o["order_id"] for o in original["proof"].get("procurement", {}).get("orders", [])
        }
        original_procurement = original["row"]["snapshot"].get("procurement") or {}
        if original_procurement.get("source_demand"):
            retained_orders.update(
                o["order_id"] for o in original_procurement.get("reused_licenses", [])
            )
    steps = {s.id: s for s in plan.steps}
    resources = {"repo_id": set(), "project_id": set()}
    tickets = set()
    for step in plan.ordered_steps():
        if not await decision(step.operation, plan_mode=True):
            raise GrantError(403, "preview_policy_denied")
        if step.arguments.get("permission") == "admin" and not await decision(
            "admin.grant", plan_mode=True
        ):
            raise GrantError(403, "preview_policy_denied")
        for key, value in step.arguments.items():
            if key in {"user_id", "assignee_id", "order_id"}:
                expected = "money.create_order" if key == "order_id" else "identity.create_user"
                retained = isinstance(value, str) and value in (
                    retained_orders if key == "order_id" else retained_users
                )
                if not retained and (
                    not isinstance(value, Ref) or steps[value.step].operation != expected
                ):
                    raise GrantError(403, "preview_scope_forbidden")
            elif isinstance(value, Ref):
                raise GrantError(403, "preview_scope_forbidden")
            if key in resources:
                if not isinstance(value, str):
                    raise GrantError(403, "preview_scope_forbidden")
                resources[key].add(value)
            if key == "ticket_ids":
                if not isinstance(value, list) or not assignment_project:
                    raise GrantError(403, "preview_scope_forbidden")
                tickets.update(value)
                resources["project_id"].add(assignment_project)
        try:
            SCHEMAS[step.operation].model_validate(
                {
                    k: "preview_reference" if isinstance(v, Ref) else v
                    for k, v in step.arguments.items()
                }
            )
        except ValueError as exc:
            raise GrantError(403, "preview_arguments_invalid") from exc
    for kind, ids in resources.items():
        for resource_id in ids:
            owner = await (
                await conn.execute(
                    "SELECT 1 FROM org_systems s JOIN org_members m "
                    "ON m.tenant=s.tenant AND m.id=s.owner_id "
                    "WHERE s.tenant=%s AND s.department_id=%s AND s.kind=%s "
                    "AND s.resource_id=%s AND m.active",
                    (subject.tenant, department, kind, resource_id),
                )
            ).fetchone()
            if not owner:
                raise GrantError(403, "preview_scope_forbidden")
    return PreviewScope(
        department_id=department,
        repos=sorted(resources["repo_id"]),
        projects=sorted(resources["project_id"]),
        ticket_ids=sorted(tickets),
        financial_feedback=await decision("preview.finance"),
        onboarding_correction_id=onboarding_correction_id,
        retained_user_ids=sorted(retained_users),
        retained_mailbox_ids=retained_mailboxes,
        retained_order_ids=sorted(retained_orders),
        procurement=procurement,
    )


class PreviewAuthority:
    """API-side issuer; callers supply the trusted planner output, never a public Plan."""

    def __init__(self, approvals, secret):
        self.approvals = approvals
        self.signer = PreviewSigner(secret)

    async def issue(
        self, subject, plan, facts, *, onboarding_correction_id=None, procurement=False
    ):
        try:
            async with self.approvals.connection() as conn:
                scope = await checked_scope(
                    conn,
                    self.approvals.policy,
                    subject,
                    plan,
                    facts.get("department_id"),
                    facts.get("project_id"),
                    onboarding_correction_id=onboarding_correction_id,
                    cipher=self.approvals.cipher,
                    procurement=procurement,
                )
            now = time.time()
            return self.signer.sign(
                PreviewAuthorization(
                    tenant=subject.tenant,
                    subject_digest=digest(subject.model_dump(mode="json")),
                    plan_digest=digest(plan.model_dump(mode="json")),
                    steps=step_bindings(plan),
                    scope=scope,
                    issued_at=now,
                    expires_at=now + TTL_SECONDS,
                )
            )
        except GrantError as exc:
            raise ApprovalError(exc.status, exc.detail) from exc
