"""P0/P1 数据面闭环：真实 PostgreSQL + 真实 Rego，覆盖审批幂等、恢复、范围与撤权。

仅标记 integration 的用例需要独立数据库；它们由
`python -m scripts.verify_integration` 在自动创建并清理的 caseflow_verify_* 库中运行。
"""

from __future__ import annotations

import os
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio
from core.graph.approval import ApprovalDecision
from core.graph.approval_service import ApprovalError, ApprovalService
from core.graph.onboarding import OnboardingFacts, PlanningRequest
from core.memory.models import OrganizationWrite
from core.memory.organization import OrganizationService, has_qualified_leader
from core.memory.service import MemoryService
from core.policy.opa_client import PolicySubject
from core.tools.payload import PlanCipher
from cryptography.fernet import Fernet

from tests.test_authorization_closure import RegoPolicy
from tests.test_planning import TEXT, TODAY, invoke, prepared_store

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def env(approval_connections):
    url = os.getenv("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL required")
    tenant = "closure-" + uuid4().hex
    policy = RegoPolicy()
    service = ApprovalService(
        url, policy, cipher=PlanCipher(Fernet.generate_key().decode()), pool=approval_connections
    )
    admin = PolicySubject(id="u_admin", role="admin", tenant=tenant)
    await OrganizationService(MemoryService(service)).put(
        admin,
        OrganizationWrite(
            expected_version=0,
            departments=[
                {"id": "frontend", "name": "Frontend"},
                {"id": "backend", "name": "Backend"},
            ],
            members=[
                {"id": "u_lead", "department_id": "frontend", "is_lead": True},
                {"id": "u_emp", "department_id": "frontend", "manager_id": "u_lead"},
                {"id": "u_emp2", "department_id": "frontend", "manager_id": "u_lead"},
                {"id": "u_lead_b", "department_id": "backend", "is_lead": True},
                {"id": "u_emp_b", "department_id": "backend", "manager_id": "u_lead_b"},
            ],
            systems=[],
        ),
    )
    try:
        yield service, tenant, policy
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
            for table in (
                "background_jobs",
                "execution_runs",
                "audit_events",
                "reconciliation_resolutions",
                "reconciliation_evidence",
                "reconciliation_events",
                "org_systems",
                "org_members",
                "org_departments",
                "org_versions",
                "memory_preferences",
                "memory_preference_versions",
            ):
                try:
                    conn.execute(f"DELETE FROM {table} WHERE tenant=%s", (tenant,))
                except psycopg.errors.UndefinedColumn:
                    conn.rollback()
                    conn.execute(f"DELETE FROM {table} WHERE request_id = ANY(%s)", (ids,))
            conn.execute("DELETE FROM approval_requests WHERE tenant=%s", (tenant,))
            conn.commit()


async def snapshot(department_id="frontend", amount_cents=None):
    store = prepared_store()
    store.states["test"]["balance_cents"] = 10000000
    facts = (
        OnboardingFacts(paid_item="developer_seat", unit_price_cents=amount_cents)
        if amount_cents
        else None
    )
    snap, _, _, _ = await invoke(facts=facts, store=store)
    snap = {**snap, "facts": {**snap["facts"], "department_id": department_id}}
    return snap


async def submit(service, tenant, *, requester="u_emp", department_id="frontend", amount=None):
    snap = await snapshot(department_id, amount)

    async def prepare():
        return snap

    subject = PolicySubject(id=requester, role="employee", tenant=tenant)
    return await service.create(
        PlanningRequest(text=TEXT, today=TODAY), subject, str(uuid4()), prepare
    )


def choice(row, reason="审核完成", operation_id=None, decision="approve"):
    return ApprovalDecision(
        decision=decision,
        reason=reason,
        plan_hash=row["plan_hash"],
        operation_id=operation_id or str(uuid4()),
    )


def lead(tenant, ident="u_lead", department="frontend"):
    return PolicySubject(
        id=ident,
        role="team_lead",
        tenant=tenant,
        department_id=department,
        managed_departments=(department,),
    )


async def audit_count(service, tenant, action):
    async with service.connection() as conn:
        row = await (
            await conn.execute(
                "SELECT count(*) AS n FROM audit_events WHERE tenant=%s AND action=%s",
                (tenant, action),
            )
        ).fetchone()
    return row["n"]


async def test_same_operation_id_replay_succeeds_without_duplicate_audit(env):
    service, tenant, _ = env
    row = await submit(service, tenant)
    operation = str(uuid4())
    first = await service.decide(row["id"], choice(row, operation_id=operation), lead(tenant))
    assert first["status"] == "approved_ready"
    assert await audit_count(service, tenant, "approval.decide") == 1

    # 相同 operation_id / plan_hash / decision / reason 的重试：返回原结果
    again = await service.decide(row["id"], choice(row, operation_id=operation), lead(tenant))
    assert again["status"] == "approved_ready"
    assert again["decision"]["actor"] == "u_lead"
    assert await audit_count(service, tenant, "approval.decide") == 1

    # 不同 operation_id 的第二次签字：语义冲突，不得改写赢家
    with pytest.raises(ApprovalError, match="approval_already_decided"):
        await service.decide(row["id"], choice(row, operation_id=str(uuid4())), lead(tenant))
    assert await audit_count(service, tenant, "approval.decide") == 1


async def test_replay_does_not_bypass_revoked_identity(env):
    service, tenant, _ = env
    row = await submit(service, tenant)
    operation = str(uuid4())
    await service.decide(row["id"], choice(row, operation_id=operation), lead(tenant))

    with psycopg.connect(service.url) as conn:
        conn.execute(
            "UPDATE org_members SET active=false WHERE tenant=%s AND id=%s", (tenant, "u_lead")
        )
        conn.commit()
    with pytest.raises(ApprovalError, match="subject_inactive"):
        await service.decide(row["id"], choice(row, operation_id=operation), lead(tenant))
    with pytest.raises(ApprovalError, match="subject_inactive"):
        await service.recover(row["id"], lead(tenant))
    assert await audit_count(service, tenant, "approval.decide") == 1


async def test_recovery_of_committed_decision_does_not_add_second_signature(env):
    service, tenant, _ = env
    row = await submit(service, tenant)
    operation = str(uuid4())
    await service.decide(row["id"], choice(row, operation_id=operation), lead(tenant))
    before = await audit_count(service, tenant, "approval.decide")

    recovered = await service.recover(row["id"], lead(tenant))
    assert recovered["decision"]["operation_id"] == operation
    assert recovered["status"] == "approved_ready"
    assert await audit_count(service, tenant, "approval.decide") == before


async def test_cross_gate_duplicate_signer_still_forbidden(env):
    """同关口重放被允许，不代表第二个关口可以让同一人再签一次。"""
    service, tenant, _ = env
    row = await submit(service, tenant)
    await service.decide(row["id"], choice(row), lead(tenant))
    # 模拟第二关口：这是 P2 的形态，第一关签字人已记录在快照的 prior_approvers 里。
    async with service.session() as (conn, _):
        fresh = await service.row(conn, row["id"], lead(tenant))
        fresh = {**fresh, "snapshot": {**fresh["snapshot"], "prior_approvers": ["u_lead"]}}
        ctx = await service._decision_context(conn, fresh, lead(tenant), replay=False)
    from core.policy.opa_client import PolicyQuery, PolicyResource

    decision = await service.policy.authorize(
        PolicyQuery(
            subject=lead(tenant),
            action="approval.decide",
            resource=PolicyResource(type="approval_request", id=row["id"]),
            context=ctx,
        )
    )
    assert decision.allow is False
    assert decision.reason == "duplicate_approver_forbidden"


async def test_history_scope_is_owner_only_for_employees(env):
    service, tenant, _ = env
    row = await submit(service, tenant, requester="u_emp2")
    await service.decide(row["id"], choice(row), lead(tenant))
    memory = MemoryService(service)

    same_dept = PolicySubject(id="u_emp", role="employee", tenant=tenant)
    assert await memory.history(same_dept, "frontend") == []
    assert [item["request_id"] for item in await memory.history(same_dept)] == []

    owner = PolicySubject(id="u_emp2", role="employee", tenant=tenant)
    assert [item["request_id"] for item in await memory.history(owner, "frontend")] == [row["id"]]

    outsider = PolicySubject(id="u_nobody", role="employee", tenant=tenant)
    assert await memory.history(outsider, "frontend") == []

    lead_view = await memory.history(lead(tenant), "frontend")
    assert [item["request_id"] for item in lead_view] == [row["id"]]


async def test_lead_cannot_read_other_department_or_other_tenant(env):
    service, tenant, _ = env
    own = await submit(service, tenant, department_id="frontend")
    other = await submit(service, tenant, requester="u_emp_b", department_id="backend")
    front = lead(tenant)
    listed = {item["id"] for item in await service.list(front)}
    assert own["id"] in listed and other["id"] not in listed
    with pytest.raises(ApprovalError, match="approval_not_found"):
        await service.get(other["id"], front)
    with pytest.raises(ApprovalError, match="approval_not_found"):
        await service.decide(other["id"], choice(other), front)

    outsider = front.model_copy(update={"tenant": "elsewhere-" + uuid4().hex})
    assert await service.list(outsider) == []


async def test_range_filtering_happens_before_pagination(env):
    """其他部门的大量新申请不能把本部门可见申请挤出前 100 条。"""
    service, tenant, _ = env
    mine = await submit(service, tenant, department_id="frontend")
    backend_tenant_requests = [
        await submit(service, tenant, requester="u_emp_b", department_id="backend")
        for _ in range(3)
    ]
    assert len(backend_tenant_requests) == 3
    front = lead(tenant)
    listed = await service.list(front, limit=2)
    assert mine["id"] in {item["id"] for item in listed}
    # Trace 详情授权走全量可见集合，而不是这个被截断的列表
    readable = await service.readable_request_ids(front)
    assert mine["id"] in readable
    assert all(item["id"] not in readable for item in backend_tenant_requests)


async def test_unknown_or_missing_approver_is_pending_assignment(env):
    service, tenant, _ = env
    unknown = await submit(service, tenant, department_id="no-such-dept")
    async with service.connection() as conn:
        assert await has_qualified_leader(conn, tenant, "no-such-dept", "u_emp") is False
    detail = await service.get(
        unknown["id"], PolicySubject(id="u_emp", role="employee", tenant=tenant)
    )
    assert detail.get("routing_status") == "pending_assignment"

    # 有部门但唯一主管被撤：也是待指派
    blocked = await submit(service, tenant, requester="u_emp_b", department_id="backend")
    with psycopg.connect(service.url) as conn:
        conn.execute(
            "UPDATE org_members SET active=false WHERE tenant=%s AND id=%s",
            (tenant, "u_lead_b"),
        )
        conn.commit()
    async with service.connection() as conn:
        assert await has_qualified_leader(conn, tenant, "backend", "u_emp_b") is False
    detail = await service.get(
        blocked["id"], PolicySubject(id="u_emp_b", role="employee", tenant=tenant)
    )
    assert detail.get("routing_status") == "pending_assignment"


async def test_high_amount_plan_requires_finance_approver(env):
    """入职里嵌 6000 元席位采购：安全/HR/普通主管都不能批，财务能力足够才可。"""
    service, tenant, _ = env
    row = await submit(service, tenant, amount=200000)
    listed = await service.get(row["id"], PolicySubject(id="u_emp", role="employee", tenant=tenant))
    assert listed["snapshot"]["facts"]["unit_price_cents"] == 200000

    for subject in (
        PolicySubject(id="u_sec", role="security_admin", tenant=tenant),
        PolicySubject(id="u_hr", role="hr", tenant=tenant),
    ):
        with pytest.raises(ApprovalError):
            await service.decide(row["id"], choice(row), subject)

    finance = PolicySubject(
        id="u_fin",
        role="finance",
        tenant=tenant,
        roles=("team_lead",),
        department_id="frontend",
        managed_departments=("frontend",),
        capabilities=("procurement.approve_high_amount",),
        approval_limit_cents=10_000_000,
    )
    decided = await service.decide(row["id"], choice(row), finance)
    assert decided["status"] == "approved_ready"


async def test_low_amount_lead_can_still_approve(env):
    service, tenant, _ = env
    row = await submit(service, tenant)
    decided = await service.decide(row["id"], choice(row), lead(tenant))
    assert decided["status"] == "approved_ready"


async def test_self_approval_and_multi_role_cannot_bypass(env):
    service, tenant, _ = env
    multi = PolicySubject(
        id="u_emp",
        role="team_lead",
        tenant=tenant,
        roles=("team_lead", "finance", "admin"),
        department_id="frontend",
        managed_departments=("frontend",),
    )
    row = await submit(service, tenant, requester="u_emp")
    with pytest.raises(ApprovalError, match="self_approval_forbidden"):
        await service.decide(row["id"], choice(row), multi)


async def test_inactive_member_cannot_read_organization(env):
    service, tenant, _ = env
    memory = MemoryService(service)
    with psycopg.connect(service.url) as conn:
        conn.execute(
            "UPDATE org_members SET active=false WHERE tenant=%s AND id=%s", (tenant, "u_lead")
        )
        conn.commit()
    with pytest.raises(ApprovalError, match="subject_inactive"):
        await OrganizationService(memory).get(lead(tenant))
    with pytest.raises(ApprovalError, match="subject_inactive"):
        await service.list(lead(tenant))


async def test_employee_cannot_reach_other_employee_history_through_api_route(env):
    """GET /v1/memory/history 直接调用 service.history，必须同样受范围约束。

    走真实 ASGI 路由（httpx.ASGITransport）而不是 TestClient：Windows 上 psycopg 异步
    需要 SelectorEventLoop，TestClient 自己的 loop 不是它。
    """
    import hashlib

    import httpx
    from apps.api.main import app
    from apps.api.settings import Settings, get_settings

    service, tenant, _ = env
    row = await submit(service, tenant, requester="u_emp2")
    await service.decide(row["id"], choice(row), lead(tenant))

    def settings_for(token, user):
        return Settings(
            _env_file=None,
            auth_credentials=[
                {
                    "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
                    "user_id": user,
                    "role": "employee",
                    "tenant": tenant,
                }
            ],
            database_url=service.url,
        )

    employee_token, owner_token = "closure-employee-token", "closure-owner-token"
    current = {"settings": settings_for(employee_token, "u_emp")}
    app.dependency_overrides[get_settings] = lambda: current["settings"]
    try:
        async with app.router.lifespan_context(app):
            # 策略换成真实 Rego 求值，不使用 ScopePolicy 之类的角色替身。
            app.state.approvals.policy = RegoPolicy()
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://caseflow") as client:
                response = await client.get(
                    "/v1/memory/history",
                    params={"department_id": "frontend"},
                    headers={"Authorization": f"Bearer {employee_token}"},
                )
                assert response.status_code == 200, response.text
                assert response.json()["items"] == []

                current["settings"] = settings_for(owner_token, "u_emp2")
                owner = await client.get(
                    "/v1/memory/history",
                    params={"department_id": "frontend"},
                    headers={"Authorization": f"Bearer {owner_token}"},
                )
                assert owner.status_code == 200, owner.text
                assert [item["request_id"] for item in owner.json()["items"]] == [row["id"]]
    finally:
        app.dependency_overrides.clear()
