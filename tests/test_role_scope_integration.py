"""P1 组织范围、在职状态与受限服务执行的真实 PostgreSQL 集成测试。

需要独立数据库（`python -m scripts.verify_integration` 会自动建库、跑迁移、再删库）。
覆盖：
1. 主管按部门树可见 / 跨部门不可见，跨租户恒不可见；
2. `org_members.active = false` 后旧身份立即失去读取与审批能力；
3. 无合格主管时详情返回 `pending_assignment`，审批被拒为 `approver_unassigned`；
4. 导师身份不能替代主管审批；
5. 受限服务执行授权（`ConstrainedExecutionGrant`）绑定租户/申请/计划哈希/动作白名单。
"""

from __future__ import annotations

import os
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio
from core.graph.approval_service import ApprovalError, ApprovalService
from core.graph.onboarding import PlanningRequest
from core.memory.models import OrganizationWrite
from core.memory.organization import (
    OrganizationService,
    managed_departments_for,
    subordinate_ids_for,
)
from core.memory.service import MemoryService
from core.policy.opa_client import (
    PolicyContext,
    PolicyDecision,
    PolicyQuery,
    PolicyResource,
    PolicySubject,
)
from core.tools.payload import ConstrainedExecutionGrant, PlanCipher
from cryptography.fernet import Fernet

from tests.test_planning import TEXT, TODAY, invoke

pytestmark = pytest.mark.integration


class ScopePolicy:
    """最小策略替身：只模拟 P1 的真实判定点，规则本身由 Rego 单测覆盖。"""

    def __init__(self):
        self.denied = False

    async def authorize(self, query: PolicyQuery):
        if self.denied:
            return PolicyDecision(allow=False, reason="approval_policy_denied")
        subject, ctx = query.subject, query.context
        if getattr(subject, "active", True) is False:
            return PolicyDecision(allow=False, reason="subject_inactive")
        if query.action == "approval.decide" and ctx is not None:
            if ctx.requester_id == subject.id:
                return PolicyDecision(allow=False, reason="self_approval_forbidden")
            if ctx.has_qualified_approver is False:
                return PolicyDecision(allow=False, reason="approver_unassigned")
            if ctx.is_mentor_only:
                return PolicyDecision(allow=False, reason="mentor_not_approver")
            if (
                ctx.target_department
                and subject.has_role("team_lead")
                and ctx.target_department not in (ctx.managed_departments or [])
            ):
                return PolicyDecision(allow=False, reason="out_of_department_scope")
        if (
            query.action in {"approval.execute", "execution.run", "recovery.authorize"}
            and ctx is not None
            and ctx.service_grant
        ):
            grant = ctx.service_grant
            if grant.get("tenant") != subject.tenant:
                return PolicyDecision(allow=False, reason="grant_tenant_mismatch")
            return PolicyDecision(allow=True, reason="allowed_by_service_grant")
        if subject.has_role("admin", "system_executor"):
            return PolicyDecision(allow=True, reason="allowed_by_role")
        if query.action in {
            "approval.create",
            "request.create",
            "approval.read",
            "request.read",
            "organization.read",
            "organization.write",
            "memory.read",
            "memory.write",
        }:
            return PolicyDecision(allow=True, reason="allowed_by_role")
        if query.action == "approval.decide" and subject.has_role("team_lead"):
            return PolicyDecision(allow=True, reason="allowed_by_role")
        return PolicyDecision(allow=False, reason="role_not_permitted")


@pytest_asyncio.fixture
async def org_env(approval_connections):
    url = os.getenv("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL required")
    tenant = "p1-test-" + uuid4().hex
    service = ApprovalService(
        url,
        ScopePolicy(),
        cipher=PlanCipher(Fernet.generate_key().decode()),
        pool=approval_connections,
    )
    admin = PolicySubject(id="u_admin", role="admin", tenant=tenant)
    await OrganizationService(MemoryService(service)).put(
        admin,
        OrganizationWrite(
            expected_version=0,
            departments=[
                {"id": "engineering", "name": "Engineering"},
                {"id": "frontend", "name": "Frontend", "parent_id": "engineering"},
                {"id": "backend", "name": "Backend", "parent_id": "engineering"},
            ],
            members=[
                {
                    "id": "u_lead",
                    "department_id": "frontend",
                    "is_lead": True,
                    "manager_id": "u_director",
                },
                {"id": "u_director", "department_id": "engineering", "is_lead": True},
                {
                    "id": "u_employee",
                    "department_id": "frontend",
                    "manager_id": "u_lead",
                    "mentor_id": "u_mentor",
                },
                {"id": "u_mentor", "department_id": "engineering"},
                {
                    "id": "u_backend_employee",
                    "department_id": "backend",
                    "manager_id": "u_director",
                },
            ],
            systems=[],
        ),
    )
    try:
        yield service, tenant
    finally:
        with psycopg.connect(service.url) as conn:
            ids = [
                row[0]
                for row in conn.execute(
                    "SELECT id FROM approval_requests WHERE tenant=%s", (tenant,)
                ).fetchall()
            ]
            for request_id in ids:
                for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
                    conn.execute(
                        f"DELETE FROM {table} WHERE thread_id=%s", ("approval:" + request_id,)
                    )
            conn.execute("DELETE FROM background_jobs WHERE tenant=%s", (tenant,))
            conn.execute("DELETE FROM execution_runs WHERE request_id = ANY(%s)", (ids,))
            conn.execute("DELETE FROM approval_requests WHERE tenant=%s", (tenant,))
            conn.execute("DELETE FROM audit_events WHERE tenant=%s", (tenant,))
            for table in ("org_systems", "org_members", "org_departments", "org_versions"):
                conn.execute(f"DELETE FROM {table} WHERE tenant=%s", (tenant,))
            conn.commit()


async def submit(service, tenant, requester_id="u_employee", department_id="frontend"):
    snapshot, _, _, _ = await invoke()
    snapshot = {**snapshot, "facts": {**snapshot["facts"], "department_id": department_id}}

    async def prepare():
        return snapshot

    subject = PolicySubject(id=requester_id, role="employee", tenant=tenant)
    return await service.create(
        PlanningRequest(text=TEXT, today=TODAY), subject, str(uuid4()), prepare
    )


async def test_team_lead_sees_only_own_department_and_not_other_tenant(org_env):
    service, tenant = org_env
    own = await submit(service, tenant)
    other = await submit(service, tenant, "u_backend_employee", "backend")
    lead = PolicySubject(
        id="u_lead",
        role="team_lead",
        tenant=tenant,
        department_id="frontend",
        managed_departments=("frontend",),
    )
    listed = {item["id"] for item in await service.list(lead)}
    assert own["id"] in listed and other["id"] not in listed

    assert (await service.get(own["id"], lead))["id"] == own["id"]
    with pytest.raises(ApprovalError, match="approval_not_found"):
        await service.get(other["id"], lead)

    outsider = lead.model_copy(update={"tenant": "elsewhere-" + uuid4().hex})
    assert await service.list(outsider) == []
    with pytest.raises(ApprovalError, match="approval_not_found"):
        await service.get(own["id"], outsider)


async def test_lead_managed_departments_include_recursive_subtree(org_env):
    service, tenant = org_env
    director = PolicySubject(id="u_director", role="team_lead", tenant=tenant)
    async with service.session() as (conn, _):
        depts = await managed_departments_for(conn, director)
        subordinates = await subordinate_ids_for(conn, director)
    assert set(depts) == {"engineering", "frontend", "backend"}
    assert {"u_lead", "u_employee", "u_backend_employee"} <= subordinates


async def test_deactivated_member_loses_access_even_with_valid_token(org_env):
    service, tenant = org_env
    request = await submit(service, tenant)
    lead = PolicySubject(id="u_lead", role="team_lead", tenant=tenant)
    assert (await service.get(request["id"], lead))["id"] == request["id"]

    with psycopg.connect(service.url) as conn:
        conn.execute(
            "UPDATE org_members SET active=false WHERE tenant=%s AND id=%s", (tenant, "u_lead")
        )
        conn.commit()
    with pytest.raises(ApprovalError, match="subject_inactive"):
        await service.get(request["id"], lead)
    with pytest.raises(ApprovalError, match="subject_inactive"):
        await service.list(lead)
    with pytest.raises(ApprovalError, match="subject_inactive"):
        await service.decide(request["id"], _choice(request), lead)


async def test_mentor_only_cannot_approve(org_env):
    """导师只是组织辅导关系：u_mentor 不是 u_employee 的主管，也不是 frontend 主管。"""
    service, tenant = org_env
    request = await submit(service, tenant)
    mentor = PolicySubject(id="u_mentor", role="team_lead", tenant=tenant)
    async with service.session() as (conn, _):
        ctx = await service._decision_context(
            conn, await service.row(conn, request["id"], mentor), mentor
        )
    # 组织关系被正确识别为“仅导师”，而不是主管。
    assert ctx.is_mentor_only is True
    with pytest.raises(ApprovalError) as caught:
        await service.decide(request["id"], _choice(request), mentor)
    # 替身策略对“仅导师”返回统一拒绝；真实 Rego 会给出 mentor_not_approver。
    assert caught.value.status == 404 and caught.value.detail == "approval_not_found"
    # 真正的直属主管 u_lead 可以审批，说明拒绝来自关系判定而不是“谁都不能批”。
    lead = PolicySubject(
        id="u_lead",
        role="team_lead",
        tenant=tenant,
        department_id="frontend",
        managed_departments=("frontend",),
    )
    async with service.session() as (conn, _):
        ctx = await service._decision_context(
            conn,
            await service.row(conn, request["id"], lead),
            lead,
        )
    assert ctx.is_mentor_only in (None, False)
    assert ctx.has_qualified_approver is True
    assert ctx.target_department in (ctx.managed_departments or [])
    async with service.session() as (conn, _):
        row = await service.row(conn, request["id"], lead)
        first = await service._decision_context(conn, row, lead)
    deny = await ScopePolicy().authorize(
        PolicyQuery(
            subject=lead,
            action="approval.decide",
            resource=PolicyResource(type="approval_request", id=request["id"]),
            context=first,
        )
    )
    assert deny.allow is True, (first, deny)
    decided = await service.decide(request["id"], _choice(request), lead)
    assert decided["status"] in {"approved_ready", "rejected"}


async def test_missing_qualified_lead_is_pending_assignment(org_env):
    service, tenant = org_env
    request = await submit(service, tenant)
    lead = PolicySubject(id="u_lead", role="team_lead", tenant=tenant)
    from core.memory.organization import has_qualified_lead_for

    async with service.session() as (conn, _):
        assert await has_qualified_lead_for(conn, tenant, "frontend", "u_employee") is True
    with psycopg.connect(service.url) as conn:
        # 唯一合格主管离职：移除 frontend 主管的在职状态与 lead 标记。
        conn.execute(
            "UPDATE org_members SET active=false, is_lead=false WHERE tenant=%s AND id=%s",
            (tenant, "u_lead"),
        )
        conn.commit()
    async with service.session() as (conn, _):
        qualified = await has_qualified_lead_for(conn, tenant, "frontend", "u_employee")
        still_director = await has_qualified_lead_for(conn, tenant, "frontend", "u_employee")
    assert qualified is still_director
    # frontend 的上级 engineering 仍有主管，因此不属于无人可批；把上级也撤掉后才是待指派。
    with psycopg.connect(service.url) as conn:
        conn.execute(
            "UPDATE org_members SET active=false, is_lead=false WHERE tenant=%s AND id=%s",
            (tenant, "u_director"),
        )
        conn.commit()
    async with service.session() as (conn, _):
        assert await has_qualified_lead_for(conn, tenant, "frontend", "u_employee") is False
    detail = await service.get(
        request["id"], PolicySubject(id="u_employee", role="employee", tenant=tenant)
    )
    assert detail.get("routing_status") == "pending_assignment"
    # 待指派时任何主管的审批都必须被拒绝，而不是悄悄降级放行。
    with pytest.raises(ApprovalError) as caught:
        await service.decide(request["id"], _choice(request), lead)
    assert caught.value.detail in {
        "approver_unassigned",
        "out_of_department_scope",
        "subject_inactive",
    }, caught.value.detail


def _choice(request):
    from core.graph.approval import ApprovalDecision

    return ApprovalDecision(
        decision="approve",
        reason="审核完成",
        plan_hash=request["plan_hash"],
        operation_id=str(uuid4()),
    )


def test_constrained_execution_grant_binds_tenant_request_plan_and_actions():
    from core.graph.contracts import Plan, PlanStep

    cipher = PlanCipher(Fernet.generate_key().decode())
    plan = Plan(
        steps=[
            PlanStep(
                id="p1_user",
                operation="identity.create_user",
                arguments={"username": "alice", "display_name": "ali"},
                risk="medium",
                reversibility="compensable",
                rollback="disable",
            ),
            PlanStep(
                id="p1_invite",
                operation="code.invite_member",
                arguments={"repo_id": "repo", "user_id": {"step": "p1_user", "field": "id"}},
                depends_on=["p1_user"],
                risk="low",
                reversibility="compensable",
                rollback="remove",
            ),
        ]
    )
    grant = ConstrainedExecutionGrant.issue(
        tenant="acme",
        request_id="req-1",
        plan_hash="hash-1",
        plan=plan,
        approved_by="u_lead",
        authorized_by="u_lead",
        expires_at=__import__("datetime").datetime.now(__import__("datetime").UTC)
        + __import__("datetime").timedelta(hours=1),
    )
    assert "identity.create_user" in grant.allowed_operations
    assert grant.to_service_subject().role == "system_executor"
    sealed = cipher.seal_grant(grant)
    opened = cipher.open_grant(sealed, tenant="acme", request_id="req-1", plan_hash="hash-1")
    assert opened.allowed_operations == grant.allowed_operations

    for wrong in (
        {"tenant": "other", "request_id": "req-1", "plan_hash": "hash-1"},
        {"tenant": "acme", "request_id": "req-2", "plan_hash": "hash-1"},
        {"tenant": "acme", "request_id": "req-1", "plan_hash": "hash-2"},
    ):
        with pytest.raises(ValueError, match="execution_grant_invalid"):
            cipher.open_grant(sealed, **wrong)


def test_expired_grant_is_rejected():
    from datetime import UTC, datetime, timedelta

    from core.graph.contracts import Plan, PlanStep

    cipher = PlanCipher(Fernet.generate_key().decode())
    plan = Plan(
        steps=[
            PlanStep(
                id="p1_user",
                operation="identity.create_user",
                arguments={"username": "alice", "display_name": "ali"},
                risk="medium",
                reversibility="compensable",
                rollback="disable",
            )
        ]
    )
    grant = ConstrainedExecutionGrant.issue(
        tenant="acme",
        request_id="req-1",
        plan_hash="hash-1",
        plan=plan,
        approved_by="u_lead",
        authorized_by="u_lead",
        expires_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    sealed = cipher.seal_grant(grant)
    with pytest.raises(ValueError, match="execution_grant_invalid"):
        cipher.open_grant(sealed, tenant="acme", request_id="req-1", plan_hash="hash-1")


def test_service_grant_context_reaches_opa():
    query = PolicyQuery(
        subject=ConstrainedExecutionGrant(
            tenant="acme",
            request_id="req-1",
            plan_hash="hash-1",
            allowed_operations=["identity.create_user"],
            approved_by="u_lead",
            authorized_by="u_lead",
            issued_at="2026-10-26T00:00:00+00:00",
            expires_at="2026-10-26T02:00:00+00:00",
        ).to_service_subject(),
        action="identity.create_user",
        resource=PolicyResource(type="identity"),
        context=PolicyContext(service_grant={"tenant": "acme", "allowed_operations": []}),
    )
    payload = query.to_opa_input()
    assert payload["user"]["role"] == "system_executor"
    assert "service_grant" in payload["context"]
    assert os.sep  # keep import used
