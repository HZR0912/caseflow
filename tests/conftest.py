"""MockCorp 测试的共享夹具与请求辅助。

`context` / `seeded` / `write` 被 test_mockcorp.py 与 test_mockcorp_oplog.py 共用，
所以放在 conftest 里。单测用 MemoryStore 替身；持久化与并发保证另由
test_mockcorp_integration.py 用真实 PostgreSQL 验证。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import sys
from uuid import uuid4

import pytest
import pytest_asyncio
from apps.api.settings import Settings, get_settings
from apps.mockcorp.main import create_app
from apps.mockcorp.models import MockSettings
from core.db.pools import approval_pool, supplier_pool
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict
from scripts.onboarding_demo_fixture import onboarding_demo_database

from tests.mockcorp_support import MemoryStore

TOKEN = "unit-test-only-token"
OTHER_TOKEN = "unit-test-other-tenant"
SERVICE_TOKEN = "unit-test-provider-service"
AUDITOR_TOKEN = "unit-test-auditor"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
SERVICE_HEADERS = {"Authorization": f"Bearer {SERVICE_TOKEN}"}
AUDITOR_HEADERS = {"Authorization": f"Bearer {AUDITOR_TOKEN}"}
GRANT_SECRET = "unit-test-provider-grant-secret"


@pytest.fixture
def unit_identity_directory(monkeypatch):
    """Explicit directory double for legacy API contract unit tests only.

    Token verification and server identity construction remain real. These tests
    do not exercise current directory membership; real PostgreSQL revocation is
    covered by test_p0_p1_http_closure and the personnel/worker integration suites.
    Never apply this fixture automatically or to integration tests.
    """
    import apps.api.auth as authentication

    async def existing_credential_subject(request, subject):
        return subject

    monkeypatch.setattr(authentication, "check_directory_subject", existing_credential_subject)


@pytest.fixture
def test_database_url(request, monkeypatch):
    url = os.getenv("DATABASE_URL")
    if request.node.get_closest_marker("private_job_queue") is None:
        if not url:
            pytest.skip("DATABASE_URL required")
        yield url
        return

    # Use libpq's effective dbname rather than the URL path, which query options may override.
    parent = url.replace("postgresql+psycopg://", "postgresql://") if url else ""
    dbname = conninfo_to_dict(parent).get("dbname", "")
    if not re.fullmatch(r"caseflow_verify_[0-9a-f]{32}", dbname):
        pytest.fail(
            "private_job_queue requires a disposable caseflow_verify database", pytrace=False
        )

    # Both pools depend on this fixture, so their teardown precedes the database drop.
    with monkeypatch.context() as patch, onboarding_demo_database(url) as child_url:
        patch.setenv("DATABASE_URL", child_url)
        yield child_url


@pytest.fixture
def supplier_connections(test_database_url):
    with supplier_pool(test_database_url) as pool:
        yield pool


@pytest_asyncio.fixture
async def approval_connections(test_database_url):
    async with approval_pool(test_database_url) as pool:
        yield pool


def pytest_asyncio_loop_factories(config, item):
    # psycopg async requires SelectorEventLoop on Windows.
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
    return {"platform": factory}


@pytest.fixture
def context():
    settings = MockSettings(
        _env_file=None,
        faults_enabled=True,
        fault_delay_s=0.001,
        code_seat_limit=2,
        provider_grant_secret=GRANT_SECRET,
    )
    store = MemoryStore(settings)
    app = create_app(store, settings)
    identities = [
        {
            "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
            "user_id": user,
            "role": role,
            "tenant": tenant,
            "capabilities": ["provider.inspect_tenant"] if role == "security_admin" else [],
        }
        for token, user, role, tenant in [
            (TOKEN, "operator", "employee", "acme"),
            (OTHER_TOKEN, "operator", "employee", "other"),
            (SERVICE_TOKEN, "svc:mockcorp", "system_executor", "acme"),
            (SERVICE_TOKEN + "-other", "svc:mockcorp", "system_executor", "other"),
            (AUDITOR_TOKEN, "auditor", "security_admin", "acme"),
            (AUDITOR_TOKEN + "-other", "auditor", "security_admin", "other"),
        ]
    ]
    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None, auth_credentials=identities
    )
    with TestClient(app, headers=HEADERS) as client:
        yield client, store, settings


def grant_headers(client, path, body, *, tenant="acme", service_token=SERVICE_TOKEN):
    """为一个具体写调用签发绑定租户/操作/参数摘要的授权头。

    这是测试侧对真实生产的模拟：生产里由执行器持有服务端密钥签发，
    这里为了让每个用例显式声明“我确实被授权写这一次”。
    """
    from core.tools.grant import CallAuthorizer

    authorizer = CallAuthorizer(GRANT_SECRET)
    operation = OPERATION_FOR_PATH(path)
    token = authorizer.issue(
        tenant=tenant,
        request_id="test-request",
        plan_hash="test-plan",
        step_id="test-step",
        operation=operation,
        arguments=body,
        policy_version="caseflow.authz.v2",
        approved_by="test-approver",
    )
    return {
        "Authorization": f"Bearer {service_token}",
        "X-Caseflow-Call-Authorization": token,
    }


def OPERATION_FOR_PATH(path: str) -> str:
    if path == "/v1/identity/users":
        return "identity.create_user"
    if path == "/v1/identity/mailboxes":
        return "identity.create_mailbox"
    if path == "/v1/code/repos":
        return "code.create_repo"
    if path == "/v1/ticket/projects":
        return "ticket.create_project"
    if path == "/v1/ticket/tickets":
        return "ticket.create_ticket"
    if path == "/v1/ticket/tickets/assign":
        return "ticket.assign_tickets"
    if path == "/v1/money/orders":
        return "money.create_order"
    if path == "/v1/money/seats":
        return "money.bind_seat"
    if path == "/v1/money/refunds":
        return "money.refund"
    if "/members" in path and "/repos/" in path:
        if path.rstrip("/").split("/")[-1] == "members":
            return "code.invite_member"
        return "code.set_permission"
    if "/password" in path:
        return "identity.reset_password"
    if "/disable" in path:
        return "identity.disable_user"
    if path == "/v1/compensations":
        return "saga.compensate"
    return "unknown.operation"


def write(client, path, body, *, key=None, method="POST", expected=201, **params):
    """写操作统一走服务身份 + 现场签发的调用授权。

    若参数本身不足以通过 pydantic（用例就是想验证 422），则不发授权头：
    供应方会在参数校验阶段先拒绝，这本身也是期望行为。
    """
    try:
        bound = _bound_body(path, body)
    except Exception:
        bound = None
    if bound is None:
        headers = {"Authorization": f"Bearer {SERVICE_TOKEN}", "Idempotency-Key": uuid4().hex}
    else:
        headers = grant_headers(client, path, bound)
        headers["Idempotency-Key"] = key or uuid4().hex
    response = client.request(method, path, json=body, headers=headers, params=params)
    assert response.status_code == expected, response.text
    return response


def _bound_body(path: str, body: dict) -> dict:
    """与供应方一致地构造“被绑定”的参数：先过 pydantic 默认值，再并入路径参数。"""
    from apps.mockcorp.models import (
        AssignTickets,
        BindSeat,
        CreateMailbox,
        CreateOrder,
        CreateProject,
        CreateRepo,
        CreateTicket,
        CreateUser,
        InviteMember,
        Refund,
        SetPermission,
    )

    schemas = {
        "/v1/identity/users": CreateUser,
        "/v1/identity/mailboxes": CreateMailbox,
        "/v1/code/repos": CreateRepo,
        "/v1/ticket/projects": CreateProject,
        "/v1/ticket/tickets": CreateTicket,
        "/v1/ticket/tickets/assign": AssignTickets,
        "/v1/money/orders": CreateOrder,
        "/v1/money/seats": BindSeat,
        "/v1/money/refunds": Refund,
    }
    schema = schemas.get(path)
    if schema is None and "/repos/" in path:
        schema = InviteMember if path.endswith("/members") else SetPermission
    normalized = schema.model_validate(body).model_dump(mode="json") if schema else dict(body)
    extra = {}
    parts = path.split("/")
    if "/repos/" in path:
        extra["repo_id"] = parts[4]
        if not path.endswith("/members"):
            extra["user_id"] = parts[6]
    if "/password" in path or "/disable" in path:
        extra["user_id"] = parts[4]
    return {**normalized, **extra}


@pytest.fixture
def seeded(context):
    client, _, _ = context
    alice = write(
        client, "/v1/identity/users", {"username": "alice", "display_name": "Alice"}
    ).json()["result"]
    bob = write(client, "/v1/identity/users", {"username": "bob", "display_name": "Bob"}).json()[
        "result"
    ]
    carol = write(
        client, "/v1/identity/users", {"username": "carol", "display_name": "Carol"}
    ).json()["result"]
    for user in [alice, carol]:
        write(
            client,
            "/v1/identity/mailboxes",
            {"user_id": user["id"], "email": user["username"] + "@example.com"},
        )
    repo = write(client, "/v1/code/repos", {"name": "frontend"}).json()["result"]
    write(client, f"/v1/code/repos/{repo['id']}/members", {"user_id": alice["id"]})
    project = write(client, "/v1/ticket/projects", {"key": "ONBOARD", "name": "Onboarding"}).json()[
        "result"
    ]
    tickets = [
        write(
            client, "/v1/ticket/tickets", {"project_id": project["id"], "title": f"Setup {i}"}
        ).json()["result"]
        for i in range(2)
    ]
    order = write(
        client, "/v1/money/orders", {"item": "design", "quantity": 2, "unit_price_cents": 100}
    ).json()["result"]
    write(client, "/v1/money/seats", {"order_id": order["id"], "user_id": alice["id"]})
    return {
        "alice": alice,
        "bob": bob,
        "carol": carol,
        "repo": repo,
        "project": project,
        "tickets": tickets,
        "order": order,
    }
