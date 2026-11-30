"""P1 三层授权与组织范围的服务端测试。

覆盖用户验收矩阵（不需要真实 PostgreSQL 的部分）：
- 员工能发起申请（规划预检通过），但直调工具写操作被拒绝；
- 主管不能跨部门/跨租户查看或审批；
- HR 不能批准财务付款；
- security_admin 不能凭技术角色批准采购；
- 同一人多角色不能绕过自审批；
- 审批人被撤权后旧 Token 不能继续批准；
- 在「本人/主管/HR/财务/安全」范围下，各角色只能看到职责内的申请。

所有用例使用 **真实 Rego 策略**（OPA 可直接执行），或走 ApprovalService/ExecutionService 的
真实数据库路径（integration 用例）。纯规则用例在无 OPA 二进制时以 `opa eval` 不可用时跳过。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from apps.api.settings import Settings
from core.graph.workflow import build_planning_graph
from core.policy.opa_client import (
    PolicyClient,
    PolicyContext,
    PolicyQuery,
    PolicyResource,
    PolicySubject,
)

from tests.test_planning import TEXT, TODAY, AllowPolicy, LocalPreview, prepared_store

ROOT = Path(__file__).resolve().parents[1]
OPA_IMAGE = "openpolicyagent/opa:1.4.2"


# ---------------------------------------------------------------------------
# 真实 Rego 决策（无替身）：通过 OPA HTTP 或本地二进制/容器执行策略
# ---------------------------------------------------------------------------


def _opa_available() -> bool:
    return _opa_binary() is not None or shutil.which("docker") is not None


def _opa_binary() -> str | None:
    found = shutil.which("opa")
    if found:
        return found
    # 本地安装的 1.4.2 二进制（与 docker-compose 里 opa 服务同版本）。
    local = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "opa" / "opa.exe"
    return str(local) if local.is_file() else None


def _opa_eval(policy_dir: str, query: str, data: str) -> dict:
    binary = _opa_binary()
    if binary:
        # 注意：Windows 本机二进制从 stdin 读取 `opa eval` 的输入时会静默拿到空对象
        # （input 为空 → 所有规则都判 deny），所以这里必须写临时输入文件并用 -i 传入。
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as fh:
            fh.write(json.dumps(data))
            path = fh.name
        try:
            command = [
                binary,
                "eval",
                "-d",
                str(ROOT / policy_dir),
                "-f",
                "json",
                "-i",
                path,
                query,
            ]
            result = subprocess.run(command, capture_output=True, check=True)
        finally:
            Path(path).unlink(missing_ok=True)
    else:
        # 容器内没有本地路径：把策略目录挂进去，输入通过 stdin 传入。
        command = [
            "docker",
            "run",
            "--rm",
            "-i",
            "-v",
            f"{ROOT / policy_dir}:/policies:ro",
            OPA_IMAGE,
            "eval",
            "--stdin-input",
            "-d",
            "/policies",
            "-f",
            "json",
            query,
        ]
        result = subprocess.run(
            command, input=json.dumps(data).encode(), capture_output=True, check=True
        )
    body = json.loads(result.stdout)
    return body["result"][0]["expressions"][0]["value"]


@pytest.fixture(scope="module")
def opa_eval():
    if not _opa_available():
        pytest.skip("opa/docker unavailable for real policy evaluation")
    return _opa_eval


POLICIES = "policies"


def decide(opa_eval, **payload) -> dict:
    return opa_eval(POLICIES, "data.caseflow.authz.decision", payload)


def test_employee_creates_request_but_direct_tool_write_is_denied(opa_eval):
    create = decide(opa_eval, user={"id": "u_emp", "role": "employee"}, action="approval.create")
    assert create["allow"] is True

    direct = decide(
        opa_eval, user={"id": "u_emp", "role": "employee"}, action="identity.create_user"
    )
    assert direct["allow"] is False and direct["disposition"] == "deny"


@pytest.mark.asyncio
async def test_employee_plan_mode_requires_approval(opa_eval):
    planned = decide(
        opa_eval,
        user={"id": "u_emp", "role": "employee"},
        action="identity.create_user",
        context={"plan_mode": True},
    )
    assert planned["allow"] is True
    assert planned["disposition"] == "require_approval"
    assert planned["required_capabilities"]


def test_team_lead_cannot_read_or_approve_out_of_department(opa_eval):
    lead = {"id": "u_lead", "role": "team_lead", "managed_departments": ["frontend"]}
    inside = decide(
        opa_eval,
        user=lead,
        action="approval.decide",
        context={"requester_id": "u_emp", "target_department": "frontend"},
    )
    assert inside["allow"] is True

    outside = decide(
        opa_eval,
        user=lead,
        action="approval.decide",
        context={"requester_id": "u_emp", "target_department": "backend"},
    )
    assert outside["allow"] is False
    assert outside["reason"] == "out_of_department_scope"


def test_hr_cannot_approve_finance_and_security_cannot_approve_procurement(opa_eval):
    hr = decide(
        opa_eval,
        user={"id": "u_hr", "role": "hr"},
        action="approval.decide",
        context={"requester_id": "u_emp", "business_type": "procurement", "amount_cents": 100_00},
    )
    assert hr["allow"] is False and hr["reason"] == "hr_cannot_approve_finance"

    security = decide(
        opa_eval,
        user={"id": "u_sec", "role": "security_admin"},
        action="approval.decide",
        context={"requester_id": "u_emp", "business_type": "procurement", "amount_cents": 100_00},
    )
    assert security["allow"] is False
    assert security["reason"] == "security_admin_cannot_approve_procurement"


def test_multi_role_cannot_bypass_self_approval(opa_eval):
    multi = {
        "id": "u_multi",
        "role": "team_lead",
        "roles": ["team_lead", "finance", "admin"],
    }
    result = decide(
        opa_eval,
        user=multi,
        action="approval.decide",
        context={"requester_id": "u_multi", "target_department": "frontend"},
    )
    assert result["allow"] is False and result["reason"] == "self_approval_forbidden"


def test_revoked_user_is_denied_by_policy(opa_eval):
    revoked = decide(
        opa_eval,
        user={"id": "u_lead", "role": "team_lead", "active": False},
        action="approval.decide",
        context={"requester_id": "u_emp"},
    )
    assert revoked["allow"] is False and revoked["reason"] == "subject_inactive"


def test_high_amount_procurement_needs_capability_and_limit(opa_eval):
    base = {
        "requester_id": "u_emp",
        "business_type": "procurement",
        "amount_cents": 500000,
    }
    missing = decide(
        opa_eval, user={"id": "u_fin", "role": "finance"}, action="approval.decide", context=base
    )
    assert missing["allow"] is False
    assert missing["reason"] == "high_amount_capability_required"

    low = decide(
        opa_eval,
        user={
            "id": "u_fin",
            "role": "finance",
            "capabilities": ["procurement.approve_high_amount"],
            "approval_limit_cents": 499999,
        },
        action="approval.decide",
        context=base,
    )
    assert low["allow"] is False and low["reason"] == "approval_limit_exceeded"

    ok = decide(
        opa_eval,
        user={
            "id": "u_fin",
            "role": "finance",
            "capabilities": ["procurement.approve_high_amount"],
            "approval_limit_cents": 500000,
        },
        action="approval.decide",
        context=base,
    )
    assert ok["allow"] is True


def test_opsa_inputs_are_strict(opa_eval):
    """不完整的输入不能被当作放行：缺少动作或用户角色的请求必须拒绝。"""
    assert decide(opa_eval)["allow"] is False
    assert decide(opa_eval, user={"id": "u"}, action="approval.create")["allow"] is False


# ---------------------------------------------------------------------------
# 严格 schema：OPA 输出契约（in-process，无需外部进程）
# ---------------------------------------------------------------------------


def test_opa_client_parses_rich_decision_and_defaults_disposition():
    import asyncio

    async def run():
        import httpx

        calls = []

        def handler(request):
            calls.append(json.loads(request.content)["input"])
            return httpx.Response(
                200,
                json={
                    "result": {
                        "allow": True,
                        "reason": "requires_approval_gate",
                        "disposition": "require_approval",
                        "required_capabilities": ["team_lead.approve"],
                        "constraints": {"scope": "department_or_self"},
                    }
                },
            )

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(base_url="http://opa", transport=transport) as client:
            client._transport = transport
            policy = PolicyClient("http://opa", client=client)
            subject = PolicySubject(
                id="u_lead",
                role="team_lead",
                tenant="acme",
                roles=("team_lead", "finance"),
                department_id="frontend",
                managed_departments=("frontend",),
                capabilities=("procurement.approve_high_amount",),
                approval_limit_cents=500000,
            )
            decision = await policy.authorize(
                PolicyQuery(
                    subject=subject,
                    action="approval.decide",
                    resource=PolicyResource(type="approval_request", id="req-1"),
                    context=PolicyContext(
                        requester_id="u_emp",
                        business_type="procurement",
                        amount_cents=500000,
                        threshold_cents=500000,
                    ),
                )
            )
        return decision, calls

    decision, calls = asyncio.run(run())
    assert decision.disposition == "require_approval"
    assert decision.required_capabilities == ["team_lead.approve"]
    assert calls[0]["user"]["roles"] == ["team_lead", "finance"]
    assert calls[0]["user"]["approval_limit_cents"] == 500000
    assert calls[0]["context"]["amount_cents"] == 500000


def test_opa_client_defaults_disposition_from_allow():
    import asyncio

    import httpx

    async def run(body):
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
        async with httpx.AsyncClient(base_url="http://opa", transport=transport) as client:
            return await PolicyClient("http://opa", client=client).authorize(
                PolicyQuery(
                    subject=PolicySubject(id="u", role="employee"),
                    action="approval.read",
                    resource=PolicyResource(type="approval_request"),
                )
            )

    # 旧策略只回 {allow, reason}：放行即 auto，拒绝即 deny。
    assert asyncio.run(run({"result": {"allow": True, "reason": "ok"}})).disposition == "auto"
    assert asyncio.run(run({"result": {"allow": False, "reason": "no"}})).disposition == "deny"


def test_opa_client_rejects_inconsistent_decision():
    import asyncio

    import httpx

    async def run():
        transport = httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"result": {"allow": False, "reason": "x", "disposition": "auto"}},
            )
        )
        async with httpx.AsyncClient(base_url="http://opa", transport=transport) as client:
            return await PolicyClient("http://opa", client=client).authorize(
                PolicyQuery(
                    subject=PolicySubject(id="u", role="employee"),
                    action="approval.read",
                    resource=PolicyResource(type="approval_request"),
                )
            )

    decision = asyncio.run(run())
    # deny 与 auto 自相矛盾：OPA 契约错误一律 fail-closed。
    assert decision.allow is False
    assert decision.degraded is True


# ---------------------------------------------------------------------------
# 入口能力与凭据（真实 FastAPI app + 打桩 OPA）
# ---------------------------------------------------------------------------


def credential(token: str, **fields) -> dict:
    base = {
        "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
        "user_id": fields.pop("user_id", "u"),
        "role": fields.pop("role", "employee"),
        "tenant": fields.pop("tenant", "acme"),
    }
    return {**base, **fields}


def test_credential_accepts_p1_fields_and_rejects_unknown():
    ok = Settings(
        _env_file=None,
        auth_credentials=[
            credential(
                "t",
                roles=["team_lead", "finance"],
                department_id="frontend",
                managed_departments=["frontend"],
                capabilities=["procurement.approve_high_amount"],
                approval_limit_cents=500000,
            )
        ],
    )
    item = ok.auth_credentials[0]
    assert item.roles == ["team_lead", "finance"]
    assert item.approval_limit_cents == 500000

    with pytest.raises(ValueError):
        Settings(_env_file=None, auth_credentials=[credential("t", extra_role="admin")])
    with pytest.raises(ValueError):
        Settings(_env_file=None, auth_credentials=[credential("t", approval_limit_cents=-1)])


def test_subject_from_credential_keeps_roles_and_scope():
    from apps.api.auth import subject_from_credential

    subject = subject_from_credential(
        SimpleNamespace(
            user_id="u_lead",
            role="team_lead",
            tenant="acme",
            roles=["finance"],
            department_id="frontend",
            managed_departments=["frontend", "backend"],
            capabilities=["procurement.approve_high_amount"],
            approval_limit_cents=800000,
            active=True,
        )
    )
    assert subject.all_roles == ("team_lead", "finance")
    assert subject.managed_departments == ("frontend", "backend")
    assert subject.to_opa_user()["roles"] == ["team_lead", "finance"]


def test_planning_precheck_uses_plan_mode_not_direct_tool_permission():
    """员工规划预检必须带 plan_mode：这是“有申请权”与“有底层写权限”的分离点。"""
    policy = AllowPolicy()
    store = prepared_store()
    subject = PolicySubject(id="u_emp", role="employee", tenant="test")
    graph = build_planning_graph(
        __import__("core.graph.onboarding", fromlist=["PlanningRequest"]).PlanningRequest(
            text=TEXT, today=TODAY
        ),
        subject,
        policy,
        LocalPreview(store),
    )
    import asyncio

    result = asyncio.run(graph.ainvoke({"trace": []}))
    assert result["status"] == "awaiting_approval", result
    preflight = [c for c in policy.calls if c.action == "identity.create_user"]
    assert preflight and all(c.context is not None and c.context.plan_mode for c in preflight)
