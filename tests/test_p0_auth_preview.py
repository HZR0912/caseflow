"""P0 regression tests: auth pool reuse, readiness probe, preview transport & secret alignment."""

from __future__ import annotations

import hashlib
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import psycopg
import pytest
from apps.api.auth import check_directory_subject, get_current_subject, subject_from_credential
from apps.api.main import app as api_app
from apps.api.settings import AuthCredential, Settings, get_settings
from apps.mockcorp.authorized_preview import authorized_preview
from apps.mockcorp.main import create_app, resolve_grant_secret
from apps.mockcorp.models import MockSettings
from apps.mockcorp.store import PostgresStore
from core.assistant.adapters import Adapters
from core.errors import ApprovalError
from core.graph.contracts import Plan, PlanStep
from core.procurement import intake
from core.tools.grant import GrantError
from core.tools.preview_auth import PreviewScope
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient
from psycopg_pool import PoolTimeout

from tests.mockcorp_support import MemoryStore
from tests.p9_demo_session import verify_demo_startup_probe


def _credential(token: str, user_id: str = "emp", role: str = "employee", *, active: bool = True):
    return AuthCredential(
        token_sha256=hashlib.sha256(token.encode("utf-8")).hexdigest(),
        user_id=user_id,
        role=role,
        tenant="t1",
        department_id="old-dept",
        active=active,
    )


def _fake_request(*, approvals=None, mockcorp=None):
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(approvals=approvals, mockcorp=mockcorp))
    )


class _FakeCursor:
    def __init__(self, row):
        self._row = row

    async def fetchone(self):
        return self._row


class _FakeAsyncConn:
    def __init__(self, handler):
        self._handler = handler

    async def execute(self, query, params=None):
        result = self._handler(query, params)
        if isinstance(result, Exception):
            raise result
        return _FakeCursor(result)


class _FakeApprovals:
    def __init__(self, handler, *, closed: bool = False):
        self.url = "postgresql://user:super_secret_pw@127.0.0.1:5432/caseflow"
        self.pool = SimpleNamespace(closed=closed)
        self._handler = handler
        self.connection_calls = 0

    @asynccontextmanager
    async def connection(self):
        self.connection_calls += 1
        yield _FakeAsyncConn(self._handler)


async def test_check_directory_subject_reuses_approvals_pool(monkeypatch):
    def forbidden_connect(*args, **kwargs):
        raise AssertionError("psycopg.connect must not be called when approvals.pool is open")

    monkeypatch.setattr(psycopg, "connect", forbidden_connect)
    approvals = _FakeApprovals(lambda q, p: {"active": True, "department_id": "eng-new"})
    subject = subject_from_credential(_credential("emp-token"))

    updated = await check_directory_subject(_fake_request(approvals=approvals), subject)

    assert approvals.connection_calls == 1
    assert updated.department_id == "eng-new"


async def test_auth_distinguishes_401_403_and_503_with_sanitized_logs(caplog):
    active_cred = _credential("good-token", user_id="emp", active=True)
    inactive_cred = _credential("disabled-token", user_id="old", active=False)
    settings = Settings(_env_file=None, auth_credentials=[active_cred, inactive_cred])

    # 1. Invalid token -> 401
    with pytest.raises(HTTPException) as exc_401:
        await get_current_subject(
            HTTPAuthorizationCredentials(scheme="Bearer", credentials="wrong-token"),
            settings,
            _fake_request(),
        )
    assert exc_401.value.status_code == 401
    assert exc_401.value.detail == "invalid_or_missing_credentials"

    # 2. Inactive credential -> 403
    with pytest.raises(HTTPException) as exc_403_cred:
        await get_current_subject(
            HTTPAuthorizationCredentials(scheme="Bearer", credentials="disabled-token"),
            settings,
            _fake_request(),
        )
    assert exc_403_cred.value.status_code == 403
    assert exc_403_cred.value.detail == "subject_inactive"

    # 3. Inactive directory member -> 403
    inactive_approvals = _FakeApprovals(lambda q, p: {"active": False, "department_id": "eng"})
    with pytest.raises(HTTPException) as exc_403_dir:
        await get_current_subject(
            HTTPAuthorizationCredentials(scheme="Bearer", credentials="good-token"),
            settings,
            _fake_request(approvals=inactive_approvals),
        )
    assert exc_403_dir.value.status_code == 403
    assert exc_403_dir.value.detail == "subject_inactive"

    # 4. Pool timeout -> 503 with sanitized log (no DSN/password/token)
    failing_approvals = _FakeApprovals(lambda q, p: PoolTimeout("pool wait timed out"))
    with (
        caplog.at_level(logging.WARNING, logger="caseflow.auth"),
        pytest.raises(HTTPException) as exc_503,
    ):
        await get_current_subject(
            HTTPAuthorizationCredentials(scheme="Bearer", credentials="good-token"),
            settings,
            _fake_request(approvals=failing_approvals),
        )
    assert exc_503.value.status_code == 503
    assert exc_503.value.detail == "identity_directory_unavailable"
    assert "category=pool_timeout" in caplog.text
    assert "super_secret_pw" not in caplog.text
    assert "good-token" not in caplog.text


async def test_check_directory_subject_rejects_closed_pool(monkeypatch, caplog):
    def forbidden_connect(*args, **kwargs):
        pytest.fail("closed approvals.pool must not fall back to psycopg.connect")

    monkeypatch.setattr(psycopg, "connect", forbidden_connect)
    approvals = _FakeApprovals(lambda q, p: None, closed=True)
    subject = subject_from_credential(_credential("emp-token"))

    with (
        caplog.at_level(logging.WARNING, logger="caseflow.auth"),
        pytest.raises(HTTPException) as exc,
    ):
        await check_directory_subject(_fake_request(approvals=approvals), subject)

    assert (exc.value.status_code, exc.value.detail) == (503, "identity_directory_unavailable")
    assert approvals.connection_calls == 0
    assert "category=pool_closed" in caplog.text
    assert "super_secret_pw" not in caplog.text


@pytest.mark.parametrize("has_original", [False, True])
async def test_health_probes_preserve_contract_and_restore_approvals(monkeypatch, has_original):
    missing = object()
    if has_original:
        monkeypatch.setattr(api_app.state, "approvals", object(), raising=False)
    else:
        monkeypatch.delattr(api_app.state, "approvals", raising=False)
    original = getattr(api_app.state, "approvals", missing)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api_app), base_url="http://test"
    ) as client:
        with monkeypatch.context() as state_patch:
            await _assert_health_probes(client, state_patch)

    assert getattr(api_app.state, "approvals", missing) is original


async def _assert_health_probes(client, state_patch):
    # /healthz remains 200 without live DB
    liveness = await client.get("/healthz")
    assert liveness.status_code == 200
    assert liveness.json()["status"] == "ok"

    # Healthy approvals -> /readyz and /healthz?check_dependencies=true return 200
    state_patch.setattr(
        api_app.state, "approvals", _FakeApprovals(lambda q, p: {"?column?": 1}), raising=False
    )
    ready = await client.get("/readyz")
    assert ready.status_code == 200
    assert ready.json()["database"] == "ok"
    assert ready.json()["directory"] == "ok"
    deep = await client.get("/healthz?check_dependencies=true")
    assert deep.status_code == 200
    assert deep.json()["directory"] == "ok"

    # Missing org_members table (sqlstate 42P01) -> 503 with database ok, directory unavailable
    class _MissingTable(psycopg.ProgrammingError):
        sqlstate = "42P01"

    def _missing_org(query, params):
        if "org_members" in query:
            return _MissingTable("relation org_members does not exist")
        return {"?column?": 1}

    state_patch.setattr(api_app.state, "approvals", _FakeApprovals(_missing_org))
    degraded = await client.get("/readyz")
    assert degraded.status_code == 503
    body = degraded.json()
    assert body["status"] == "unavailable"
    assert body["database"] == "ok"
    assert body["directory"] == "unavailable"
    assert body["reason"] == "directory_schema_unavailable"


def _sample_procurement_context():
    return intake.ProcurementContext(
        requester_id="emp",
        department_id="front",
        purpose="dev",
        total_cents=5500,
        policy_version="v1",
        threshold_cents=500000,
        high_amount=False,
        assignee_ids=["emp"],
        assignments={
            "ci-seat": [
                {
                    "person_id": "emp",
                    "user_id": "emp",
                    "identity_user_id": "u_emp",
                    "display_name": "emp",
                    "department_id": "front",
                }
            ]
        },
        quotes=[
            {
                "item_id": "ci-seat",
                "name": "CI Seat",
                "vendor": "MockCorp",
                "quantity": 1,
                "unit_price_cents": 5500,
                "total_cents": 5500,
                "currency": "CNY",
                "quote": "q-token",
                "expires_at": 4102444800,
                "available_seats": 10,
                "valid_until": "2100-01-01T00:00:00+00:00",
                "catalog_version": "v1",
                "purpose": "procurement_quote_v1",
                "tenant": "t1",
            }
        ],
        review_reasons=[],
    )


async def test_procurement_preview_follows_mockcorp_transport_mcp_stdio(monkeypatch):
    calls = []

    class _FakePreviewClient:
        def __init__(self, transport):
            self.transport = transport

        async def preview(self, plan, *, authorization=None):
            calls.append((self.transport, authorization, len(plan.steps)))
            return {"ok": False, "ready_for_approval": True, "steps": [], "business_diff": []}

    class _FakeAuthority:
        def __init__(self, service, secret):
            self.secret = secret

        async def issue(self, subject, plan, facts, *, procurement=False):
            assert procurement is True
            return "signed-preview-token"

    fake_context = _sample_procurement_context()

    async def _fake_resolve(*args, **kwargs):
        return {}, fake_context

    async def _fake_supplier_access(request, settings, subject):
        yield SimpleNamespace(client=None, base_url="http://mockcorp", bearer="Bearer svc")

    settings = Settings(
        _env_file=None,
        mockcorp_transport="mcp_stdio",
        provider_grant_secret="shared-secret",
    )

    monkeypatch.setattr("apps.api.procurement.get_settings_dep", lambda req: settings)
    monkeypatch.setattr("apps.api.procurement.get_supplier_access", _fake_supplier_access)
    monkeypatch.setattr(intake, "resolve", _fake_resolve)
    monkeypatch.setattr("core.tools.preview_auth.PreviewAuthority", _FakeAuthority)
    monkeypatch.setattr(
        "core.tools.mcp_gateway.preview_client",
        lambda s, bearer: _FakePreviewClient("mcp_stdio"),
    )
    monkeypatch.setattr(
        "core.graph.workflow.HttpPreviewClient",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("HttpPreviewClient must not be used when mockcorp_transport=mcp_stdio")
        ),
    )

    request = SimpleNamespace(
        headers={"authorization": "Bearer emp-token"},
        path_params={},
        app=SimpleNamespace(state=SimpleNamespace(supplier_client=None)),
    )
    subject = subject_from_credential(_credential("emp-token"))
    adapter = Adapters(SimpleNamespace(), subject, request)

    result = await _prepare_test_procurement(adapter)

    assert calls == [("mcp_stdio", "signed-preview-token", 2)]
    assert result["preview"]["ready_for_approval"] is True
    assert result["preview"]["total_cents"] == 5500


async def _prepare_test_procurement(adapter):
    return await adapter.prepare(
        "procurement",
        {
            "text": "采购",
            "purpose": "dev",
            "lines": [
                {
                    "item_id": "ci-seat",
                    "quantity": 1,
                    "assignee_ids": ["emp"],
                    "quote": "q-token",
                }
            ],
            "expected_total_cents": 5500,
        },
        correction_id=None,
    )


_PREVIEW_UNAVAILABLE = (503, "assistant_procurement_preview_unavailable")


@pytest.mark.parametrize(
    ("transport", "failure", "expected"),
    [
        pytest.param(
            "mcp_stdio",
            GrantError(403, "preview_scope_forbidden"),
            (403, "preview_scope_forbidden"),
            id="mcp-scope",
        ),
        pytest.param(
            "mcp_stdio",
            GrantError(409, "quote_catalog_changed"),
            (409, "quote_catalog_changed"),
            id="mcp-conflict",
        ),
        pytest.param(
            "mcp_stdio",
            GrantError(410, "quote_expired"),
            (410, "quote_expired"),
            id="mcp-expired",
        ),
        pytest.param(
            "mcp_stdio",
            (403, {"error": {"code": "preview_authorization_invalid"}}),
            (403, "preview_authorization_invalid"),
            id="mcp-provider-envelope",
        ),
        pytest.param(
            "mcp_stdio",
            GrantError(409, "private_provider_detail"),
            _PREVIEW_UNAVAILABLE,
            id="mcp-unknown-code",
        ),
        pytest.param(
            "mcp_stdio",
            GrantError(502, "mcp_result_invalid"),
            _PREVIEW_UNAVAILABLE,
            id="mcp-invalid-result",
        ),
        pytest.param(
            "mcp_stdio",
            httpx.ConnectError("private_provider_detail"),
            _PREVIEW_UNAVAILABLE,
            id="mcp-transport-error",
        ),
        pytest.param(
            "http",
            (502, ["provider unavailable"]),
            _PREVIEW_UNAVAILABLE,
            id="http-json-array",
        ),
        pytest.param(
            "http",
            (502, {"detail": {"reason": "timeout"}}),
            _PREVIEW_UNAVAILABLE,
            id="http-non-string-detail",
        ),
        pytest.param(
            "http",
            (403, {"detail": "preview_scope_forbidden"}),
            (403, "preview_scope_forbidden"),
            id="http-scope",
        ),
        pytest.param(
            "http",
            (403, {"detail": "private_provider_detail"}),
            _PREVIEW_UNAVAILABLE,
            id="http-unknown-code",
        ),
        pytest.param(
            "http",
            (503, {"detail": "preview_scope_forbidden"}),
            _PREVIEW_UNAVAILABLE,
            id="http-status-code-mismatch",
        ),
    ],
)
async def test_preview_maps_safe_errors(monkeypatch, caplog, transport, failure, expected):
    def reply(request):
        if isinstance(failure, Exception):
            raise failure
        status, body = failure
        return httpx.Response(status, json=body, request=request)

    async def _mcp_protocol(self, operation, payload, *, token):
        assert operation == "plan.preview"
        return reply(httpx.Request("POST", "http://mockcorp/v1/preview"))

    class _FakeAuthority:
        def __init__(self, service, secret):
            pass

        async def issue(self, subject, plan, facts, *, procurement=False):
            return "signed-preview-token"

    fake_context = _sample_procurement_context()

    async def _fake_resolve(*args, **kwargs):
        return {}, fake_context

    async def _fake_supplier_access(request, settings, subject):
        yield SimpleNamespace(client=None, base_url="http://mockcorp", bearer="Bearer svc")

    settings = Settings(
        _env_file=None,
        mockcorp_transport=transport,
        provider_grant_secret="shared-secret",
    )

    monkeypatch.setattr("apps.api.procurement.get_settings_dep", lambda req: settings)
    monkeypatch.setattr("apps.api.procurement.get_supplier_access", _fake_supplier_access)
    monkeypatch.setattr(intake, "resolve", _fake_resolve)
    monkeypatch.setattr("core.tools.preview_auth.PreviewAuthority", _FakeAuthority)
    monkeypatch.setattr("core.tools.mcp_gateway.McpToolGateway.protocol", _mcp_protocol)

    request = SimpleNamespace(
        headers={"authorization": "Bearer emp-token"},
        path_params={},
        app=SimpleNamespace(state=SimpleNamespace(supplier_client=None)),
    )
    subject = subject_from_credential(_credential("emp-token"))
    adapter = Adapters(SimpleNamespace(), subject, request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        request.app.state.supplier_client = client
        with pytest.raises(ApprovalError) as exc:
            await _prepare_test_procurement(adapter)
    assert (exc.value.status, exc.value.detail) == expected
    assert "private_provider_detail" not in caplog.text


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/v1/money/quotes", {"item_id": "ci-seat", "quantity": 1}),
        ("/v1/money/quotes/confirm", {"quote": "invalid-quote"}),
    ],
)
def test_mockcorp_quote_requires_configured_secret(monkeypatch, path, payload):
    token = "emp-token"
    settings = Settings(
        _env_file=None, provider_grant_secret="", auth_credentials=[_credential(token)]
    )
    mock_cfg = MockSettings(_env_file=None, provider_grant_secret="")
    monkeypatch.setattr("apps.mockcorp.main.get_settings", lambda: settings)
    mock_app = create_app(MemoryStore(mock_cfg), mock_cfg)
    mock_app.dependency_overrides[get_settings] = lambda: settings

    with TestClient(mock_app) as client:
        assert client.get("/healthz").status_code == 200
        response = client.post(path, headers={"Authorization": f"Bearer {token}"}, json=payload)

    assert response.status_code == 503
    assert response.json() == {"detail": "quote_secret_not_configured"}


def test_mockcorp_secret_unification_between_quote_and_preview(monkeypatch):
    # Explicit MOCKCORP_PROVIDER_GRANT_SECRET takes precedence;
    # empty falls back to PROVIDER_GRANT_SECRET.
    app_settings = Settings(_env_file=None, provider_grant_secret="fallback-secret")
    empty_mock = MockSettings(_env_file=None, provider_grant_secret="")
    explicit_mock = MockSettings(_env_file=None, provider_grant_secret="explicit-secret")
    assert resolve_grant_secret(empty_mock, app_settings) == "fallback-secret"
    assert resolve_grant_secret(explicit_mock, app_settings) == "explicit-secret"

    # End-to-end HTTP check: only PROVIDER_GRANT_SECRET is set;
    # MOCKCORP_PROVIDER_GRANT_SECRET is empty.
    token = "emp-token"
    cred = _credential(token, user_id="emp", role="employee")
    settings = Settings(
        _env_file=None,
        provider_grant_secret="shared-only-secret",
        auth_credentials=[cred],
    )
    mock_cfg = MockSettings(_env_file=None, provider_grant_secret="")
    store = MemoryStore(mock_cfg)
    mock_app = create_app(store, mock_cfg)
    mock_app.dependency_overrides[get_settings] = lambda: settings

    captured_secrets = []

    def _spy_authorized_preview(st, stg, signer, tok, subj, plan):
        captured_secrets.append(signer.secret)
        return {"ok": True, "ready_for_approval": True, "steps": [], "business_diff": []}

    monkeypatch.setattr("apps.mockcorp.main.authorized_preview", _spy_authorized_preview)

    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(mock_app) as client:
        quote_resp = client.post(
            "/v1/money/quotes", headers=headers, json={"item_id": "ci-seat", "quantity": 1}
        )
        assert quote_resp.status_code == 200, quote_resp.text
        confirm_resp = client.post(
            "/v1/money/quotes/confirm",
            headers=headers,
            json={"quote": quote_resp.json()["quote"]},
        )
        assert confirm_resp.status_code == 200, confirm_resp.text

        sample_plan = Plan(
            steps=[
                PlanStep(
                    id="order_1",
                    operation="money.create_order",
                    arguments={"item": "ci-seat", "quantity": 1, "unit_price_cents": 5500},
                    risk="high",
                    reversibility="compensable",
                    rollback="refund",
                )
            ]
        )
        preview_resp = client.post(
            "/v1/preview",
            headers=headers,
            json=sample_plan.model_dump(mode="json"),
        )
        assert preview_resp.status_code == 200, preview_resp.text

    assert captured_secrets == ["shared-only-secret"]


def test_authorized_preview_falls_back_to_settings_provider_grant_secret(monkeypatch):
    captured = {}

    class _DummyConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, *args, **kwargs):
            return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])

    class _DummyPostgresStore(PostgresStore):
        def __init__(self, settings):
            self.settings = settings

        def _connect(self):
            return _DummyConn()

        def _write_log(self, *args, **kwargs):
            return None

    scope = PreviewScope(
        department_id="front",
        repos=[],
        projects=[],
        ticket_ids=[],
        financial_feedback=False,
        procurement=True,
    )
    grant = SimpleNamespace(scope=scope)

    class _DummySigner:
        def verify(self, token, subject, plan):
            return grant

    async def _fake_checked_scope(*args, **kwargs):
        return scope

    def _spy_simulate(state, plan, **kwargs):
        captured["quote_secret"] = kwargs["quote_secret"]
        return {"ok": False, "ready_for_approval": True, "steps": []}

    monkeypatch.setattr("apps.mockcorp.authorized_preview.checked_scope", _fake_checked_scope)
    monkeypatch.setattr("apps.mockcorp.authorized_preview.simulate", _spy_simulate)

    store = _DummyPostgresStore(MockSettings(_env_file=None, provider_grant_secret=""))
    settings = Settings(_env_file=None, provider_grant_secret="fallback-quote-secret")
    subject = subject_from_credential(_credential("emp-token"))
    plan = Plan(
        steps=[
            PlanStep(
                id="order",
                operation="money.create_order",
                arguments={"item": "ci-seat", "quantity": 1, "unit_price_cents": 5500},
                risk="high",
                reversibility="compensable",
                rollback="refund",
            )
        ]
    )

    result = authorized_preview(store, settings, _DummySigner(), "tok", subject, plan)

    assert captured["quote_secret"] == "fallback-quote-secret"
    assert result["ready_for_approval"] is True


async def test_verify_demo_startup_probe_covers_login_and_emp_preview_with_zero_orders():
    store = MemoryStore(MockSettings(_env_file=None))
    seen = []

    class _StubClient:
        async def get(self, path, *, headers=None):
            seen.append(("GET", path, (headers or {}).get("Authorization")))
            if path == "/readyz":
                return httpx.Response(
                    200, json={"status": "ok", "database": "ok", "directory": "ok"}
                )
            if path == "/v1/workspace/capabilities":
                actor = (headers or {}).get("Authorization", "").removeprefix("Bearer ")
                return httpx.Response(
                    200,
                    json={
                        "member_active": True,
                        "can_request_procurement": actor == "emp",
                        "can_review_requests": actor == "lead",
                    },
                )
            raise AssertionError(f"unexpected GET {path}")

        async def post(self, path, *, headers=None, json=None):
            seen.append(("POST", path, (headers or {}).get("Authorization")))
            if path == "/v1/procurement/quote":
                return httpx.Response(
                    200,
                    json={
                        "item_id": json["item_id"],
                        "quantity": json["quantity"],
                        "total_cents": 5500,
                        "quote": "signed-quote",
                    },
                )
            if path == "/v1/assistant/conversations":
                return httpx.Response(201, json={"id": "conv-1"})
            if path == "/v1/assistant/conversations/conv-1/turns":
                return httpx.Response(200, json={"version": 1})
            if path == "/v1/assistant/conversations/conv-1/proposals":
                assert json["request"]["expected_total_cents"] == 5500
                assert json["request"]["lines"][0]["assignee_ids"] == ["emp"]
                return httpx.Response(
                    200,
                    json={
                        "preview": {
                            "full_plan_preview_ready": True,
                            "ready_for_approval": True,
                            "total_cents": 5500,
                        }
                    },
                )
            raise AssertionError(f"unexpected POST {path}")

    await verify_demo_startup_probe(_StubClient(), store, "t1")

    assert ("GET", "/readyz", None) in seen
    assert ("POST", "/v1/procurement/quote", "Bearer hr") in seen
    assert ("GET", "/v1/workspace/capabilities", "Bearer emp") in seen
    assert ("GET", "/v1/workspace/capabilities", "Bearer lead") in seen
    assert ("POST", "/v1/procurement/quote", "Bearer emp") in seen
    assert ("POST", "/v1/assistant/conversations/conv-1/proposals", "Bearer emp") in seen
    assert store.snapshot("t1")["orders"] == {}
