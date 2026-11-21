"""P0/P1 规则与供应方边界回归。

策略使用本机真实 OPA 二进制；HTTP 用 TestClient/ASGI，供应方存储用内存。
本文件不证明真实 PostgreSQL 事务或完整执行链；三者联动的证明在
test_p0_p1_http_closure.py，供应方与 worker 的进程恢复在 test_mockcorp_integration.py。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from core.policy.opa_client import OPADecision, PolicyDecision
from core.tools.payload import ConstrainedExecutionGrant

ROOT = Path(__file__).resolve().parents[1]


def _opa_binary() -> str | None:
    found = shutil.which("opa")
    if found:
        return found
    local = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "opa" / "opa.exe"
    return str(local) if local.is_file() else None


def opa_decision(payload: dict) -> dict:
    """真实 Rego 求值：输入写临时文件再 `opa eval`（Windows 下 stdin 不可靠）。"""
    binary = _opa_binary()
    if binary is None:
        pytest.skip("OPA binary not available for real policy evaluation")
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False))
        path = fh.name
    try:
        proc = subprocess.run(
            [
                binary,
                "eval",
                "-d",
                str(ROOT / "policies"),
                "-f",
                "json",
                "-i",
                path,
                "data.caseflow.authz.decision",
            ],
            capture_output=True,
        )
    finally:
        Path(path).unlink(missing_ok=True)
    assert proc.returncode == 0, proc.stderr.decode()
    body = json.loads(proc.stdout)
    return body["result"][0]["expressions"][0]["value"]


class RegoPolicy:
    """把真实 OPA 求值包装成 PolicyClient 的接口，供服务层与 API 路由使用。"""

    def __init__(self):
        self.calls: list[dict] = []

    async def authorize(self, query):
        payload = query.to_opa_input()
        self.calls.append(payload)
        decision = opa_decision(payload)
        parsed = OPADecision.model_validate(decision)
        return PolicyDecision(
            allow=parsed.allow,
            reason=parsed.reason,
            disposition=parsed.disposition or ("auto" if parsed.allow else "deny"),
            required_capabilities=parsed.required_capabilities,
            constraints=parsed.constraints,
        )


# ---------------------------------------------------------------------------
# 纯 Rego：复合业务审批与受限授权（不需要数据库）
# ---------------------------------------------------------------------------


def test_high_amount_embedded_in_onboarding_requires_finance():
    """入职里嵌 6000 元席位采购时，安全角色不能签字，财务能力不足也不行。"""
    context = {
        "requester_id": "u_emp",
        "business_type": "onboarding_with_procurement",
        "amount_cents": 600000,
        "threshold_cents": 500000,
    }
    security = opa_decision(
        {
            "user": {"id": "u_sec", "role": "security_admin"},
            "action": "approval.decide",
            "context": context,
        }
    )
    assert security["allow"] is False

    hr = opa_decision(
        {"user": {"id": "u_hr", "role": "hr"}, "action": "approval.decide", "context": context}
    )
    assert hr["allow"] is False

    plain_lead = opa_decision(
        {
            "user": {"id": "u_lead", "role": "team_lead"},
            "action": "approval.decide",
            "context": context,
        }
    )
    assert plain_lead["allow"] is False

    capable_finance = opa_decision(
        {
            "user": {
                "id": "u_fin",
                "role": "finance",
                "roles": ["team_lead"],
                "capabilities": ["procurement.approve_high_amount"],
                "approval_limit_cents": 600000,
            },
            "action": "approval.decide",
            "context": context,
        }
    )
    assert capable_finance["allow"] is True


@pytest.mark.parametrize(
    "amount,expect_allow",
    [(499999, True), (500000, False), (500001, False)],
)
def test_threshold_boundaries(amount, expect_allow):
    """< 500000 分可由合格主管批准；>= 500000 分必须高额财务能力且额度足够。"""
    decision = opa_decision(
        {
            "user": {"id": "u_lead", "role": "team_lead"},
            "action": "approval.decide",
            "context": {
                "requester_id": "u_emp",
                "business_type": "onboarding_with_procurement",
                "amount_cents": amount,
                "threshold_cents": 500000,
            },
        }
    )
    assert decision["allow"] is expect_allow


def test_replay_is_allowed_but_cross_gate_duplicate_is_not():
    base = {
        "user": {"id": "u_lead", "role": "team_lead"},
        "action": "approval.decide",
        "context": {
            "requester_id": "u_emp",
            "target_department": "frontend",
            "managed_departments": ["frontend"],
            "prior_approvers": ["u_lead"],
            "decided_by": "u_lead",
        },
    }
    blocked = opa_decision(base)
    assert blocked["allow"] is False and blocked["reason"] == "duplicate_approver_forbidden"

    replay_ctx = {**base["context"], "idempotent_replay": True, "prior_approvers": []}
    replay = opa_decision({**base, "context": replay_ctx})
    assert replay["allow"] is True
    assert (
        opa_decision({**base, "context": {**base["context"], "idempotent_replay": True}})["allow"]
        is False
    )

    # 冒名重放：授权人不是原签字人
    impostor = opa_decision(
        {
            "user": {"id": "u_other", "role": "team_lead"},
            "action": "approval.decide",
            "context": {**replay_ctx, "decided_by": "u_lead"},
        }
    )
    assert impostor["allow"] is False and impostor["reason"] == "replay_actor_mismatch"


def test_unknown_department_is_not_a_qualified_approver():
    decision = opa_decision(
        {
            "user": {"id": "u_lead", "role": "team_lead"},
            "action": "approval.decide",
            "context": {
                "requester_id": "u_emp",
                "target_department": "nope",
                "has_qualified_approver": False,
            },
        }
    )
    assert decision["allow"] is False
    assert decision["reason"] == "out_of_department_scope"


def test_expired_grant_cannot_authorize_execution():
    grant = ConstrainedExecutionGrant(
        tenant="acme",
        request_id="req-1",
        plan_hash="hash-1",
        allowed_operations=["identity.create_user"],
        issued_at="2026-10-26T00:00:00+00:00",
        expires_at="2026-10-26T01:00:00+00:00",
        approved_by="u_lead",
        authorized_by="u_lead",
    )
    decision = opa_decision(
        {
            "user": {"id": "svc:executor", "role": "system_executor", "tenant": "acme"},
            "action": "identity.create_user",
            "context": {"service_grant": grant.to_opa_grant()},
        }
    )
    assert decision["allow"] is False


def test_provider_call_authorization_blocks_target_and_argument_swap():
    """网关签出的调用授权绑定租户/操作/参数；换目标或改参数都会被供应方拒绝。"""
    from core.tools.grant import CallAuthorizer, GrantError

    authorizer = CallAuthorizer("integration-secret")
    token = authorizer.issue(
        tenant="acme",
        request_id="req-1",
        plan_hash="hash-1",
        step_id="p1_user",
        operation="identity.create_user",
        arguments={"username": "alice", "display_name": "Alice"},
        policy_version="caseflow.authz.v2",
        approved_by="u_lead",
    )
    fresh = CallAuthorizer("integration-secret")
    ok = fresh.verify(
        token,
        tenant="acme",
        operation="identity.create_user",
        arguments={"username": "alice", "display_name": "Alice"},
    )
    assert ok.request_id == "req-1" and ok.step_id == "p1_user"

    for changed in (
        {"tenant": "other", "operation": "identity.create_user"},
        {"tenant": "acme", "operation": "identity.create_mailbox"},
    ):
        with pytest.raises(GrantError):
            CallAuthorizer("integration-secret").verify(
                token,
                arguments={"username": "alice", "display_name": "Alice"},
                **changed,
            )
    with pytest.raises(GrantError):
        CallAuthorizer("integration-secret").verify(
            token,
            tenant="acme",
            operation="identity.create_user",
            arguments={"username": "bob", "display_name": "Alice"},
        )
    # 同一份授权不能重复投递
    replayer = CallAuthorizer("integration-secret")
    replayer.verify(
        token,
        tenant="acme",
        operation="identity.create_user",
        arguments={"username": "alice", "display_name": "Alice"},
    )
    with pytest.raises(GrantError):
        replayer.verify(
            token,
            tenant="acme",
            operation="identity.create_user",
            arguments={"username": "alice", "display_name": "Alice"},
        )


def test_opa_failures_never_allow():
    """OPA 不可用 / 未定义 / 契约错误一律 fail-closed。"""
    import asyncio

    from core.policy.opa_client import PolicyClient, PolicyQuery, PolicyResource, PolicySubject

    async def run(body=None, error=None):
        handler = (
            (lambda request: (_ for _ in ()).throw(error))
            if error
            else (lambda request: httpx.Response(200, content=json.dumps(body).encode()))
        )
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(base_url="http://opa", transport=transport) as client:
            return await PolicyClient("http://opa", client=client).authorize(
                PolicyQuery(
                    subject=PolicySubject(id="u", role="employee"),
                    action="approval.decide",
                    resource=PolicyResource(type="approval_request"),
                )
            )

    assert asyncio.run(run(error=httpx.ConnectError("down"))).allow is False
    assert asyncio.run(run(body={})).allow is False
    assert asyncio.run(run(body={"result": {"allow": "yes", "reason": "x"}})).allow is False
    assert (
        asyncio.run(
            run(body={"result": {"allow": False, "reason": "x", "disposition": "auto"}})
        ).allow
        is False
    )


# ---------------------------------------------------------------------------
# 真实供应方边界：个人凭证不能写，服务身份也要逐调用授权
# ---------------------------------------------------------------------------


def test_provider_rejects_personal_credentials_and_unbound_service_writes():
    from apps.api.settings import Settings, get_settings
    from apps.mockcorp.main import create_app
    from apps.mockcorp.models import MockSettings
    from fastapi.testclient import TestClient

    from tests.mockcorp_support import MemoryStore

    secret = "provider-boundary-secret"
    tenant = "acme"
    settings = MockSettings(_env_file=None, provider_grant_secret=secret)
    store = MemoryStore(settings)
    app = create_app(store, settings)
    identities = [
        {
            "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
            "user_id": user,
            "role": role,
            "tenant": tenant,
        }
        for token, user, role in [
            ("personal-employee", "u_emp", "employee"),
            ("personal-lead", "u_lead", "team_lead"),
            ("service", "svc:mockcorp", "system_executor"),
        ]
    ]
    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None, auth_credentials=identities
    )
    with TestClient(app) as client:
        for token in ("personal-employee", "personal-lead"):
            response = client.post(
                "/v1/identity/users",
                json={"username": "shadow", "display_name": "Shadow"},
                headers={"Authorization": f"Bearer {token}", "Idempotency-Key": uuid4().hex},
            )
            assert response.status_code == 403
        assert store.snapshot(tenant)["users"] == {}

        # 服务身份但没带调用授权：仍然拒绝
        response = client.post(
            "/v1/identity/users",
            json={"username": "shadow", "display_name": "Shadow"},
            headers={"Authorization": "Bearer service", "Idempotency-Key": uuid4().hex},
        )
        assert response.status_code == 403
        assert store.snapshot(tenant)["users"] == {}

        # 带了正确授权才允许，且可以幂等重放
        from core.tools.grant import CallAuthorizer

        body = {"username": "alice", "display_name": "Alice"}
        token = CallAuthorizer(secret).issue(
            tenant=tenant,
            request_id="req-1",
            plan_hash="hash-1",
            step_id="p1_user",
            operation="identity.create_user",
            arguments=body,
            policy_version="caseflow.authz.v2",
            approved_by="u_lead",
        )
        headers = {
            "Authorization": "Bearer service",
            "Idempotency-Key": "provider-ok",
            "X-Caseflow-Call-Authorization": token,
        }
        created = client.post("/v1/identity/users", json=body, headers=headers)
        assert created.status_code == 201
        assert len(store.snapshot(tenant)["users"]) == 1

        # 同一份授权不能换参数再写一次
        swapped = client.post(
            "/v1/identity/users",
            json={"username": "bob", "display_name": "Bob"},
            headers={**headers, "Idempotency-Key": "provider-swap"},
        )
        assert swapped.status_code == 403
        assert len(store.snapshot(tenant)["users"]) == 1


def test_provider_reads_and_inspection_are_scoped():
    from apps.api.settings import Settings, get_settings
    from apps.mockcorp.main import create_app
    from apps.mockcorp.models import MockSettings
    from fastapi.testclient import TestClient

    from tests.mockcorp_support import MemoryStore

    settings = MockSettings(_env_file=None, provider_grant_secret="read-scope-secret")
    store = MemoryStore(settings)
    app = create_app(store, settings)
    identities = [
        {
            "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
            "user_id": user,
            "role": role,
            "tenant": "acme",
            "capabilities": ["provider.inspect_tenant"] if token == "auditor" else [],
        }
        for token, user, role in [
            ("employee", "u_emp", "employee"),
            ("unknown", "u_x", "cto"),
            ("auditor", "u_aud", "security_admin"),
            ("specialist", "u_specialist", "security_admin"),
        ]
    ]
    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None, auth_credentials=identities
    )
    with TestClient(app) as client:
        employee = {"Authorization": "Bearer employee"}
        unknown = {"Authorization": "Bearer unknown"}
        auditor = {"Authorization": "Bearer auditor"}
        assert client.get("/v1/state", headers=employee).status_code == 403
        assert client.get("/v1/state", headers=auditor).status_code == 200
        assert (
            client.get("/v1/state", headers={"Authorization": "Bearer specialist"}).status_code
            == 403
        )
        # 未登记角色不能读租户快照
        assert client.get("/v1/state", headers=unknown).status_code == 403
        # oplog 是审计流水，只有安全管理员/管理员可读
        assert client.get("/v1/oplog", headers=employee).status_code == 403
        assert client.get("/v1/oplog", headers=auditor).status_code == 200


def test_personal_credentials_alone_cannot_authorize_http_preview():
    """Legitimate planning is exercised by real directory/OPA linked tests."""
    from apps.api.settings import Settings, get_settings
    from apps.mockcorp.main import create_app
    from apps.mockcorp.models import MockSettings
    from fastapi.testclient import TestClient

    from tests.mockcorp_support import MemoryStore

    settings = MockSettings(_env_file=None, provider_grant_secret="preview-secret")
    store = MemoryStore(settings)
    app = create_app(store, settings)
    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None,
        auth_credentials=[
            {
                "token_sha256": hashlib.sha256(b"emp").hexdigest(),
                "user_id": "u_emp",
                "role": "employee",
                "tenant": "acme",
            }
        ],
    )
    from core.graph.contracts import Plan, PlanStep

    plan = Plan(
        steps=[
            PlanStep(
                id="p1_user",
                operation="identity.create_user",
                arguments={"username": "alice", "display_name": "Alice"},
                risk="medium",
                reversibility="compensable",
                rollback="disable",
            )
        ]
    )
    with TestClient(app) as client:
        before = store.snapshot("acme")
        response = client.post(
            "/v1/preview",
            json=plan.model_dump(mode="json"),
            headers={"Authorization": "Bearer emp"},
        )
        assert response.status_code == 403
        assert response.json()["detail"] == "preview_authorization_required"
        assert store.snapshot("acme") == before
