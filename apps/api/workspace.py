"""P8 工作台能力视图：前端据此决定入口可见性，授权仍由各业务路由独立完成。

约束：
1. 只读。这里不决定任何业务动作的成败，任何写动作仍调用对应路由的
   `service.require(...)` / OPA 判定；页面隐藏按钮不是授权。
2. 每个字段由服务端可信事实（OPA 判定、组织目录）得出，不接受客户端自报角色。
3. 探针上下文与真实路由一致：personnel.* 需要限定的资源部门与本人/所辖范围，
   inventory.* 需要目标系统；否则"没有职责"会被误判成"有职责"。
4. fail-closed：判定失败或身份停用时全部为 false，而不是默认放开。
"""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from core.policy.opa_client import PolicyContext, PolicyQuery, PolicyResource
from fastapi import APIRouter
from pydantic import BaseModel

from apps.api.approvals import ApprovalDep
from apps.api.auth import SubjectDep

router = APIRouter(prefix="/v1/workspace", tags=["workspace"])


class BusinessCapability(BaseModel):
    can_start: bool
    can_read_candidates: bool
    scope: Literal["none", "self", "managed", "object"]
    reason_code: str | None = None


class BusinessCapabilities(BaseModel):
    onboarding: BusinessCapability
    procurement: BusinessCapability
    offboarding: BusinessCapability
    role_change: BusinessCapability


class WorkspaceViews(BaseModel):
    assistant: bool = True
    workspace: bool = True
    workspace_scope: Literal["self", "authorized"]
    duty: Literal["employee", "manager", "hr", "finance", "security", "operations"]
    duties: list[Literal["employee", "manager", "hr", "finance", "security", "operations"]] = []


class WorkspaceCapabilities(BaseModel):
    """入口提示，不构成针对具体对象或动作的授权。"""

    can_review_requests: bool
    can_execute: bool
    can_authorize_recovery: bool
    can_reconcile: bool
    can_resolve: bool
    can_request_procurement: bool
    can_read_ledger: bool
    can_manage_threshold: bool
    can_prepare_personnel: bool
    can_confirm_personnel: bool
    can_review_handover: bool
    can_read_personnel: bool
    can_request_personnel: bool
    can_read_trace: bool
    readable_inventory_systems: list[Literal["identity", "code", "ticket", "money"]]
    tenant: str
    member_active: bool
    organization_version: int = 0
    managed_departments: list[str]
    roles: list[str]
    schema_version: Literal[2] = 2
    recommended_view: Literal["assistant", "workspace"]
    businesses: BusinessCapabilities
    views: WorkspaceViews


def _query(subject, action: str, *, department: str | None = None, **context) -> PolicyQuery:
    return PolicyQuery(
        subject=subject,
        action=action,
        resource=PolicyResource(type="approval_request", department_id=department),
        context=PolicyContext(**context) if context else None,
    )


PROCUREMENT_POLICY_UNAVAILABLE = "procurement_policy_unavailable"


async def procurement_create_decision(subject, service):
    return await service.policy.authorize(_query(subject, "approval.create"))


@router.get("/capabilities", response_model=WorkspaceCapabilities)
async def capabilities(subject: SubjectDep, service: ApprovalDep) -> dict:
    from core.memory.organization import ensure_active_member, managed_departments_for

    async with service.connection() as conn:
        member = await ensure_active_member(conn, subject)
        departments = await managed_departments_for(conn, subject) if member else []
        version = await (
            await conn.execute(
                "SELECT version FROM org_versions WHERE tenant=%s", (subject.tenant,)
            )
        ).fetchone()
    department = subject.department_id or (departments[0] if departments else None)
    scope = {
        "requester_id": subject.id,
        "target_id": subject.id,
        "target_department": department,
        "managed_departments": list(departments) or ([department] if department else []),
    }

    async def allows(action: str, kind: str) -> bool:
        if kind == "plain":
            decision = await service.policy.authorize(_query(subject, action))
        elif kind == "self":
            decision = await service.policy.authorize(_query(subject, action, target_id=subject.id))
        elif kind == "scoped":
            decision = await service.policy.authorize(
                _query(subject, action, department=department, **scope)
            )
        else:
            raise ValueError(kind)
        return decision.allow

    probes: dict[str, tuple[str, str]] = {
        "can_review_requests": ("approval.decide", "plain"),
        "can_execute": ("approval.execute", "plain"),
        "can_authorize_recovery": ("recovery.authorize", "plain"),
        "can_reconcile": ("approval.reconcile", "plain"),
        "can_resolve": ("approval.resolve", "plain"),
        "can_read_ledger": ("money.read_ledger", "plain"),
        "can_manage_threshold": ("finance.policy.manage", "plain"),
        "can_prepare_personnel": ("personnel.prepare", "scoped"),
        "can_confirm_personnel": ("personnel.hr_confirm", "scoped"),
        "can_review_handover": ("personnel.handover_review", "scoped"),
        "can_read_personnel": ("personnel.read", "self"),
        "can_request_personnel": ("personnel.request", "scoped"),
        "can_read_trace": ("trace.read", "plain"),
    }
    # Keep a degraded policy response distinct from a real denial. Both are fail-closed.
    procurement_decision = await procurement_create_decision(subject, service)
    result: dict[str, Any] = {
        "can_request_procurement": bool(
            member and procurement_decision.allow and not procurement_decision.degraded
        ),
    }
    for name, (action, kind) in probes.items():
        if name == "can_read_personnel" and not member:
            # 没有目录记录时不能自证"读自己"的资格；保留拒绝而不是放开。
            result[name] = False
            continue
        result[name] = await allows(action, kind)

    # 资产盘点按系统逐项判定：只展示真正可读的系统入口。
    readable = []
    for system in ("identity", "code", "ticket", "money"):
        decision = await service.policy.authorize(
            _query(
                subject, "inventory.read", department=department, **scope, inventory_system=system
            )
        )
        if decision.allow:
            readable.append(system)
    result["readable_inventory_systems"] = readable
    result.update(
        {
            "tenant": subject.tenant,
            "member_active": bool(member),
            "organization_version": version["version"] if version else 0,
            "managed_departments": list(departments),
            "roles": list(subject.all_roles),
        }
    )
    from core.access_lifecycle.personnel import permit
    from core.errors import ApprovalError
    from core.graph.onboarding_p5 import _can_request_for, candidate_scope
    from core.procurement.intake import candidate_scope as procurement_candidate_scope

    async with service.connection() as conn:
        _, procurement_departments = await procurement_candidate_scope(conn, subject)
        onboarding_read, onboarding_start, onboarding_scope = False, False, "none"
        onboarding_reason = None
        try:
            current_member, candidate_departments = await candidate_scope(conn, subject)
            onboarding_read = True
            onboarding_scope = "managed" if candidate_departments else "self"
            onboarding_start = result["can_request_procurement"] and await _can_request_for(
                conn, subject, {"person_id": subject.id, **current_member}
            )
            if not onboarding_start:
                onboarding_reason = "onboarding_creation_not_authorized"
        except ApprovalError as exc:
            if exc.status != 403:
                raise
            onboarding_reason = exc.detail
        personnel_start = False
        if member:
            try:
                await permit(conn, service, subject, member, "personnel.request")
                personnel_start = True
            except ApprovalError as exc:
                if exc.status != 403:
                    raise
    personnel_scope = (
        "managed"
        if personnel_start and departments and subject.has_role("hr", "team_lead")
        else "self"
        if personnel_start
        else "none"
    )
    personnel = dict(
        can_start=personnel_start,
        can_read_candidates=False,
        scope=personnel_scope,
        reason_code="personnel_candidate_directory_not_available"
        if personnel_start
        else "personnel_request_not_authorized",
    )
    result["businesses"] = {
        "onboarding": dict(
            can_start=onboarding_start,
            can_read_candidates=onboarding_read,
            scope=onboarding_scope,
            reason_code=onboarding_reason,
        ),
        "procurement": dict(
            can_start=result["can_request_procurement"],
            can_read_candidates=True,
            scope="managed" if procurement_departments else "self",
            reason_code=(
                "assistant_org_membership_required"
                if not member
                else PROCUREMENT_POLICY_UNAVAILABLE
                if procurement_decision.degraded
                else "approval_create_not_authorized"
                if not result["can_request_procurement"]
                else None
            ),
        ),
        "offboarding": personnel,
        "role_change": personnel,
    }
    duty = "employee"
    if subject.has_role("finance") and (result["can_review_requests"] or result["can_read_ledger"]):
        duty = "finance"
    elif subject.has_role("hr") and result["can_confirm_personnel"]:
        duty = "hr"
    elif subject.has_role("security_admin") and (
        result["can_reconcile"] or result["can_review_requests"]
    ):
        duty = "security"
    elif member and member["is_lead"] and result["can_review_requests"]:
        duty = "manager"
    elif (subject.has_role("admin") and result["can_read_trace"]) or result["can_manage_threshold"]:
        duty = "operations"
    result["schema_version"] = 2
    result["recommended_view"] = "assistant" if duty == "employee" else "workspace"
    duties = ["employee"]
    if member:
        if (
            member["is_lead"]
            and departments
            and subject.has_role("team_lead")
            and result["can_review_requests"]
        ):
            duties.append("manager")
        if subject.has_role("hr") and result["can_confirm_personnel"]:
            duties.append("hr")
        if subject.has_role("finance") and (
            result["can_review_requests"] or result["can_read_ledger"]
        ):
            duties.append("finance")
        if subject.has_role("security_admin") and (
            result["can_reconcile"] or result["can_review_requests"]
        ):
            duties.append("security")
        if subject.has_role("admin") and result["can_read_trace"]:
            duties.append("operations")
    result["views"] = dict(
        assistant=True,
        workspace=True,
        duty=duty,
        duties=duties,
        workspace_scope="self" if duty == "employee" else "authorized",
    )
    return result


@router.get("/requests/{request_id}/assistant-link")
async def assistant_link(request_id: UUID, subject: SubjectDep, service: ApprovalDep):
    """Read the existing submission relation only; never return private session content.

    Business visibility is independent of the owner's private conversation scope.
    Deletion/expiry/revocation must remove the navigation while preserving the approval.
    """
    from core.assistant.service import Conversations
    from core.errors import ApprovalError

    async with service.connection() as conn:
        row = await service.row(conn, str(request_id), subject)
        await service.readable(row, subject, conn=conn)
        proofs = await (
            await conn.execute(
                "SELECT s.id FROM assistant_submissions p JOIN memory_sessions s "
                "ON s.id=p.session_id WHERE p.request_kind='approval' AND p.request_id=%s "
                "AND s.tenant=%s AND s.owner_id=%s ORDER BY p.created_at DESC LIMIT 1",
                (str(request_id), subject.tenant, subject.id),
            )
        ).fetchone()
        if not proofs:
            return {"conversation_id": None}
        conversations = Conversations(service)
        try:
            session = await conversations.row(conn, subject, proofs["id"])
            await conversations.admit(subject, session["business_type"])
        except ApprovalError as exc:
            if exc.status not in {403, 404, 410}:
                raise
            return {"conversation_id": None}
        return {"conversation_id": proofs["id"]}
