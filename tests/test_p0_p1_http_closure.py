"""Actual HTTP routes, OPA server and PostgreSQL; only synthetic identities and faults."""

import asyncio
import hashlib
import json
import os
import socket
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from apps.api.auth import subject_from_credential
from apps.api.main import app as source_app
from apps.api.settings import Settings, get_settings
from apps.mockcorp.main import create_app
from apps.mockcorp.models import MockSettings
from apps.mockcorp.service import MockCorp
from apps.mockcorp.store import PostgresStore
from core.graph.approval_service import ApprovalService
from core.graph.onboarding import PlanningRequest
from core.graph.providers import FallbackInterpreter
from core.graph.workflow import HttpPreviewClient, build_planning_graph
from core.jobs.service import BackgroundJobs
from core.memory.models import OrganizationWrite
from core.memory.organization import OrganizationService
from core.memory.recall import RecallInterpreter
from core.memory.service import MemoryService
from core.obs.runtime import Runtime
from core.obs.store import TraceStore
from core.policy.opa_client import PolicyClient
from core.tools.execution import RetryPolicy
from core.tools.grant import CallAuthorizer, GrantError
from core.tools.payload import PlanCipher, PreparedApproval
from core.tools.preview_auth import PreviewAuthority
from cryptography.fernet import Fernet
from fastapi import FastAPI, Request

from tests.test_authorization_closure import _opa_binary
from tests.test_planning import TEXT, TODAY

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def opa_server():
    binary = _opa_binary()
    assert binary is not None, "real OPA required; this suite must not silently skip"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [
            binary,
            "run",
            "--server",
            f"--addr=127.0.0.1:{port}",
            str(Path(__file__).resolve().parents[1] / "policies"),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(100):
            try:
                if httpx.get(url + "/health", timeout=0.2, trust_env=False).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.05)
        else:
            pytest.fail("OPA did not start")
        yield url
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest_asyncio.fixture
async def closed(approval_connections, supplier_connections, opa_server, monkeypatch):
    import apps.api.approvals as approval_api
    import apps.api.main as main_api
    import apps.mockcorp.main as provider_api
    from apps.api.policies import corpus
    from core.rag.ingest import with_context_prefixes
    from core.rag.store import PolicyStore

    url = os.environ["DATABASE_URL"]
    assert "/caseflow_verify_" in url
    tenant = "closed-" + uuid4().hex
    specs = [
        ("emp", "employee", "front", [], [], None),
        ("peer", "employee", "front", [], [], None),
        ("lead", "team_lead", "front", [], [], None),
        ("other", "team_lead", "back", [], [], None),
        ("back_emp", "employee", "back", [], [], None),
        ("hr", "hr", "front", [], [], None),
        ("security", "security_admin", "front", [], ["provider.inspect_tenant"], None),
        (
            "finance",
            "finance",
            "front",
            ["team_lead"],
            ["procurement.approve_high_amount"],
            2000000,
        ),
        ("plain_finance", "finance", "front", [], [], None),
        ("limited", "finance", "front", ["team_lead"], ["procurement.approve_high_amount"], 499999),
        ("intern", "intern", "front", [], [], None),
        ("admin", "admin", "front", [], [], None),
        ("service", "system_executor", None, [], [], None),
    ]
    identities = [
        {
            "token_sha256": hashlib.sha256(name.encode()).hexdigest(),
            "user_id": name,
            "role": role,
            "tenant": tenant,
            "department_id": department,
            "managed_departments": [department] if department and role != "employee" else [],
            "roles": roles,
            "capabilities": capabilities,
            "approval_limit_cents": limit,
        }
        for name, role, department, roles, capabilities, limit in specs
    ]
    holder = [
        Settings(
            _env_file=None,
            database_url=url,
            opa_url=opa_server,
            auth_credentials=identities,
            execution_encryption_key=Fernet.generate_key().decode(),
            provider_service_identity="service",
            provider_grant_secret="isolated-grant-secret",
            mockcorp_url="http://provider",
            planning_providers=[],
            env="test",
        )
    ]
    subjects = {item.user_id: subject_from_credential(item) for item in holder[0].auth_credentials}
    policy_client = httpx.AsyncClient(base_url=opa_server, trust_env=False, timeout=2.0)
    policy = PolicyClient(opa_server, client=policy_client)
    service = ApprovalService(
        url,
        policy,
        cipher=PlanCipher(holder[0].execution_encryption_key.get_secret_value()),
        pool=approval_connections,
        approvers_provider=lambda: [
            subject_from_credential(item).model_dump(mode="json")
            for item in holder[0].auth_credentials
        ],
    )
    config = MockSettings(
        _env_file=None,
        initial_balance_cents=10000000,
        code_seat_limit=1000,
        faults_enabled=True,
        provider_grant_secret="isolated-grant-secret",
    )
    store = PostgresStore(url, config, pool=supplier_connections)
    supplier = MockCorp(store, config)
    # Isolated initialization uses the existing domain transaction service, never business SQL.
    refs = {}
    for department in ("front", "back"):
        for kind, operation, args in (
            ("repo_id", "code.create_repo", {"name": department}),
            (
                "project_id",
                "ticket.create_project",
                {"key": department.upper(), "name": department},
            ),
        ):
            reply = supplier.execute(
                tenant, operation, args, key="seed-" + department + kind, actor="seed:isolated-test"
            )
            assert reply.status == 201
            refs[department, kind] = reply.body["result"]["id"]
    await OrganizationService(MemoryService(service)).put(
        subjects["admin"],
        OrganizationWrite(
            expected_version=0,
            departments=[{"id": "front", "name": "Front"}, {"id": "back", "name": "Back"}],
            members=[
                {
                    "id": name,
                    "department_id": department,
                    "is_lead": name in {"lead", "other"},
                    "manager_id": "other" if department == "back" else "lead",
                }
                for name, _, department, _, _, _ in specs
                if department and name not in {"lead", "other"}
            ]
            + [
                {"id": "lead", "department_id": "front", "is_lead": True},
                {"id": "other", "department_id": "back", "is_lead": True},
            ],
            systems=[
                {
                    "department_id": department,
                    "kind": kind,
                    "resource_id": resource,
                    "owner_id": "lead" if department == "front" else "other",
                }
                for (department, kind), resource in refs.items()
            ],
        ),
    )
    provider = create_app(store, config)
    provider.dependency_overrides[get_settings] = lambda: holder[0]
    preview_calls = []

    async def capture_preview(request):
        if request.url.path == "/v1/preview":
            preview_calls.append((json.loads(request.content), dict(request.headers)))

    provider_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=provider),
        base_url="http://provider",
        event_hooks={"request": [capture_preview]},
    )
    jobs = BackgroundJobs(
        service,
        lambda: holder[0],
        provider_client=provider_client,
        retry=RetryPolicy(base_delay=0, max_delay=0, max_inline_delay=0),
    )
    api = FastAPI()
    api.include_router(source_app.router)
    api.exception_handlers.update(source_app.exception_handlers)
    api.state.approvals = service
    api.state.policy = policy
    api.state.background_jobs = jobs
    api.state.observability = Runtime(holder[0])
    api.dependency_overrides[get_settings] = lambda: holder[0]
    monkeypatch.setattr(approval_api, "get_settings", lambda: holder[0])
    monkeypatch.setattr(main_api, "get_settings", lambda: holder[0])
    monkeypatch.setattr(provider_api, "get_settings", lambda: holder[0])
    monkeypatch.setattr(
        approval_api,
        "HttpPreviewClient",
        lambda base, bearer: HttpPreviewClient(base, bearer, provider_client),
    )

    def preview_client(request: Request):
        return HttpPreviewClient(
            "http://provider", request.headers["authorization"], provider_client
        )

    api.dependency_overrides[main_api.get_preview_client] = preview_client
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://caseflow")
    data = dict(
        client=client,
        provider=provider_client,
        service=service,
        jobs=jobs,
        store=store,
        tenant=tenant,
        subjects=subjects,
        holder=holder,
        refs=refs,
        policy=policy,
        api=api,
        preview_calls=preview_calls,
    )
    policy_store = PolicyStore(url)
    try:
        await policy_store.open()
        api.state.policy_store = policy_store
        chunks, _ = corpus()
        await policy_store.ingest(with_context_prefixes(list(chunks.values())), embed=False)
        yield data
    finally:
        api.state.policy_store = None
        await policy_store.close()
        await client.aclose()
        await provider_client.aclose()
        await policy.aclose()
        await policy_client.aclose()
        await api.state.observability.close()


def auth(name):
    return {"Authorization": "Bearer " + name}


async def submit(c, who="emp", amount=None, count=3, department="front"):
    facts = {
        "department_id": department,
        "permission": "read",
        "role": "employee",
        "employees": [{"name": f"Test Person {i}", "username": f"test{i}"} for i in range(count)],
        "quantity": count,
        "repo_id": c["refs"][department, "repo_id"],
        "project_id": c["refs"][department, "project_id"],
        "email_domain": "example.com",
        "start_date": "2026-10-28",
        "end_date": "2026-12-31",
    }
    if amount is not None:
        facts.update(paid_item="developer_seat", unit_price_cents=amount)
    row = await freeze_legacy_request(
        c,
        {"text": TEXT, "today": TODAY.isoformat(), "facts": facts},
        actor=who,
    )
    assert row["status"] == "awaiting_approval", row
    return row


async def freeze_legacy_request(c, body, *, actor="emp", key=None):
    """Create a historical v1/v2 fixture through the unchanged business service.

    New P5 submissions require stable HR person IDs. Legacy contract tests still need
    their historical plan shapes, hashes and Saga groups. This fixture keeps production
    planning, read authorization, plan confirmation, audit and transactional creation;
    it does not expose a production HTTP bypass or insert approval/effect rows directly.
    New P5 tests verify actual HTTP submission, including rejecting free-name creation.
    """
    request = PlanningRequest.model_validate(body)
    subject = c["service"].current_subject(actor, c["tenant"])
    assert subject is not None
    settings = c["holder"][0]
    authority = PreviewAuthority(c["service"], settings.provider_grant_secret.get_secret_value())

    async def prepare():
        captured = []
        graph = build_planning_graph(
            request,
            subject,
            c["policy"],
            HttpPreviewClient(settings.mockcorp_url, "Bearer " + actor, c["provider"]),
            interpreter=RecallInterpreter(
                FallbackInterpreter(settings.planning_providers),
                MemoryService(c["service"]),
                subject,
            ),
            execution_sink=captured.append,
            request_validator=lambda facts: c["service"].validate_request_facts(subject, facts),
            preview_authorizer=lambda plan, facts: authority.issue(subject, plan, facts),
        )
        snapshot = await graph.ainvoke({"trace": []})
        return PreparedApproval(snapshot, captured[0]) if captured else snapshot

    return await c["service"].create(request, subject, key or str(uuid4()), prepare)


def decision(row, **changes):
    return {
        "decision": "approve",
        "reason": "checked",
        "plan_hash": row["plan_hash"],
        "operation_id": str(uuid4()),
        **changes,
    }


async def test_actual_employee_submit_provider_denials_and_execution(closed):
    c = closed
    row = await submit(c)
    before = c["store"].snapshot(c["tenant"])
    assert all(
        set(item) <= {"step_id", "status", "code"} for item in row["snapshot"]["preview"]["steps"]
    )
    # A read-only dry-run must not become a balance/resource inspection bypass.
    from core.graph.contracts import Plan, PlanStep

    money_preview = Plan(
        steps=[
            PlanStep(
                id="order",
                operation="money.create_order",
                arguments={"item": "seat", "quantity": 1, "unit_price_cents": 1},
                risk="high",
                reversibility="compensable",
                rollback="refund",
            )
        ]
    )
    response = await c["provider"].post(
        "/v1/preview", json=money_preview.model_dump(mode="json"), headers=auth("emp")
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "preview_authorization_required"
    assert c["store"].snapshot(c["tenant"]) == before
    for path, body in (
        ("/v1/identity/users", {"username": "bypass", "display_name": "Bypass"}),
        ("/v1/code/repos", {"name": "bypass"}),
        ("/v1/money/orders", {"item": "seat", "quantity": 1, "unit_price_cents": 1}),
        ("/v1/compensations", {"operation": "identity.create_user", "source_key": "other"}),
    ):
        response = await c["provider"].post(
            path, json=body, headers={**auth("emp"), "Idempotency-Key": uuid4().hex}
        )
        assert response.status_code == 403, response.text
        dry = await c["provider"].post(
            path,
            params={"dry_run": True},
            json=body,
            headers={**auth("emp"), "Idempotency-Key": uuid4().hex},
        )
        assert dry.status_code == 403
    assert c["store"].snapshot(c["tenant"]) == before
    assert (await c["provider"].get("/v1/state", headers=auth("emp"))).status_code == 403
    for path in (
        "/v1/oplog",
        "/v1/code/repos",
        f"/v1/code/repos/{c['refs']['front', 'repo_id']}",
    ):
        assert (await c["provider"].get(path, headers=auth("emp"))).status_code == 403
    approved = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/decision", json=decision(row), headers=auth("lead")
    )
    assert approved.status_code == 200, approved.text
    result = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/execute", headers=auth("lead")
    )
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "succeeded", result.text
    state = c["store"].snapshot(c["tenant"])
    assert len(state["users"]) == len(state["mailboxes"]) == 3
    logs = c["store"].oplog(c["tenant"], limit=500)["items"]
    writes = [item for item in logs if not item["dry_run"] and item["actor"] == "service"]
    assert len(writes) == 12
    again = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/execute", headers=auth("lead")
    )
    assert again.status_code == 200 and again.json() == result.json()
    assert c["store"].snapshot(c["tenant"]) == state


async def test_decision_replay_binds_original_reason_before_redaction(closed):
    c = closed
    row = await submit(c, count=1)
    body = decision(row, reason="Verified first@example.com")
    for _ in range(2):
        response = await c["client"].post(
            f"/v1/approval-requests/{row['id']}/decision", headers=auth("lead"), json=body
        )
        assert response.status_code == 200, response.text
    assert "first@example.com" not in response.text
    conflict = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/decision",
        headers=auth("lead"),
        json={**body, "reason": "Verified second@example.com"},
    )
    assert conflict.status_code == 409
    assert not c["store"].snapshot(c["tenant"])["users"]


@pytest.mark.parametrize(
    "amount,actor",
    [(499999, "lead"), (500000, "finance"), (500001, "finance"), (200000, "finance")],
)
async def test_financial_plan_boundaries_and_roles(closed, amount, actor):
    c = closed
    row = await submit(c, amount=amount, count=3 if amount == 200000 else 1)
    assert c["service"]._business_metadata(row["snapshot"])[1] == (
        600000 if amount == 200000 else amount
    )
    denied_actors = ["security", "hr", "plain_finance"]
    if amount >= 500000 or amount == 200000:
        denied_actors += ["limited", "lead"]
    for denied in denied_actors:
        response = await c["client"].post(
            f"/v1/approval-requests/{row['id']}/decision", json=decision(row), headers=auth(denied)
        )
        assert response.status_code in {403, 404}, (denied, response.text)
    approved = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/decision", json=decision(row), headers=auth(actor)
    )
    assert approved.status_code == 200, approved.text
    # Finance approves the whole composite plan only with its independently configured lead role.
    result = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/execute", headers=auth("lead")
    )
    assert result.status_code == 200 and result.json()["status"] == "succeeded", result.text
    state = c["store"].snapshot(c["tenant"])
    assert len(state["orders"]) == (3 if amount == 200000 else 1)
    assert state["balance_cents"] == 10000000 - (600000 if amount == 200000 else amount)


async def test_decision_crash_replay_conflict_and_revocation(closed, monkeypatch):
    c = closed
    row = await submit(c)
    body = decision(row)
    original = c["service"].drive

    async def crash(conn, graph, saved):
        if saved.get("decision"):
            raise RuntimeError("after decision commit")
        return await original(conn, graph, saved)

    monkeypatch.setattr(c["service"], "drive", crash)
    with pytest.raises(RuntimeError, match="after decision commit"):
        await c["client"].post(
            f"/v1/approval-requests/{row['id']}/decision", json=body, headers=auth("lead")
        )
    monkeypatch.setattr(c["service"], "drive", original)
    recovered = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/recover", headers=auth("lead")
    )
    assert recovered.status_code == 200 and recovered.json()["status"] == "approved_ready"
    replay = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/decision", json=body, headers=auth("lead")
    )
    assert replay.status_code == 200 and replay.json()["decision"] == recovered.json()["decision"]
    for changed in ({"reason": "changed"}, {"decision": "reject"}, {"operation_id": str(uuid4())}):
        response = await c["client"].post(
            f"/v1/approval-requests/{row['id']}/decision",
            json={**body, **changed},
            headers=auth("lead"),
        )
        assert response.status_code == 409
    async with c["service"].connection() as conn:
        audits = await (
            await conn.execute(
                "SELECT count(*) AS n FROM audit_events "
                "WHERE request_id=%s AND action='approval.decide'",
                (row["id"],),
            )
        ).fetchone()
    assert audits["n"] == 1
    identities = [
        item.model_copy(update={"role": "employee", "managed_departments": []})
        if item.user_id == "lead"
        else item
        for item in c["holder"][0].auth_credentials
    ]
    c["holder"][0] = c["holder"][0].model_copy(update={"auth_credentials": identities})
    for action in ("decision", "recover"):
        response = await c["client"].post(
            f"/v1/approval-requests/{row['id']}/{action}",
            json=body if action == "decision" else None,
            headers=auth("lead"),
        )
        assert response.status_code in {403, 404}


async def set_inactive(c, name):
    org = OrganizationService(MemoryService(c["service"]))
    current = await org.get(c["subjects"]["admin"])
    await org.put(
        c["subjects"]["admin"],
        OrganizationWrite(
            expected_version=current["version"],
            departments=current["departments"],
            members=[
                {**item, "active": False} if item["id"] == name else item
                for item in current["members"]
            ],
            systems=[
                {**item, "owner_id": "finance"} if item["owner_id"] == name else item
                for item in current["systems"]
            ],
        ),
    )


async def test_directory_disable_blocks_every_existing_protected_surface(closed):
    c = closed
    row = await submit(c)
    await set_inactive(c, "emp")
    for path in (
        "/v1/approval-requests/identity",
        "/v1/approval-requests",
        f"/v1/approval-requests/{row['id']}",
        "/v1/memory/history",
        "/v1/memory/organization",
        "/v1/traces",
        "/v1/audit/chain",
        "/v1/memory/preferences",
    ):
        response = await c["client"].get(path, headers=auth("emp"))
        assert response.status_code == 403, (path, response.text)
    for path, body in (
        ("/v1/guardrails/check", {"text": "hello", "today": TODAY.isoformat()}),
        ("/v1/policy/check", {"action": "policy.read", "resource_type": "policy"}),
        ("/v1/plans/preview", {"text": TEXT, "today": TODAY.isoformat()}),
    ):
        response = await c["client"].post(path, json=body, headers=auth("emp"))
        assert response.status_code == 403, (path, response.text)
    response = await c["provider"].post(
        "/v1/preview", json=row["snapshot"]["plan"], headers=auth("emp")
    )
    assert response.status_code == 403


async def test_runtime_approver_disable_stops_next_write(closed, monkeypatch):
    from core.tools.gateway import HttpToolGateway

    c = closed
    row = await submit(c)
    await c["client"].post(
        f"/v1/approval-requests/{row['id']}/decision", json=decision(row), headers=auth("lead")
    )
    original = HttpToolGateway.call
    calls = []

    async def revoke_after_first(gateway, step, args, key):
        result = await original(gateway, step, args, key)
        calls.append(step.id)
        if len(calls) == 1:
            assert result.status == "succeeded"
            await set_inactive(c, "lead")
        return result

    monkeypatch.setattr(HttpToolGateway, "call", revoke_after_first)
    result = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/execute", headers=auth("lead")
    )
    assert result.status_code == 403 and result.json()["detail"] == "subject_inactive"
    assert calls == ["p1_user"]
    state = c["store"].snapshot(c["tenant"])
    assert len(state["users"]) == 1 and not state["mailboxes"] and not state["orders"]


class DropOneResponse(httpx.AsyncBaseTransport):
    def __init__(self, transport):
        self.transport, self.dropped = transport, False

    async def handle_async_request(self, request):
        response = await self.transport.handle_async_request(request)
        if not self.dropped and request.url.path == "/v1/identity/users":
            self.dropped = True
            await response.aread()
            assert response.status_code == 201
            raise httpx.ReadTimeout("injected response loss after real provider commit")
        return response


async def test_response_loss_restart_duplicate_delivery_and_grant_binding(closed):
    c = closed
    row = await submit(c)
    await c["client"].post(
        f"/v1/approval-requests/{row['id']}/decision", json=decision(row), headers=auth("lead")
    )
    transport = DropOneResponse(c["provider"]._transport)
    c["provider"]._transport = transport
    c["jobs"].retry = RetryPolicy(base_delay=0.05, max_delay=0.05, max_inline_delay=0)
    first = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/execute", headers=auth("lead")
    )
    assert first.status_code == 200 and first.json()["status"] == "retry_waiting", first.text
    assert first.json()["steps"][0]["outcome_unknown"] is True
    async with c["service"].connection() as conn:
        before = await (
            await conn.execute(
                "SELECT * FROM execution_authorizations WHERE request_id=%s", (row["id"],)
            )
        ).fetchone()
    await asyncio.sleep(0.08)
    restarted = BackgroundJobs(
        c["service"],
        lambda: c["holder"][0],
        provider_client=c["provider"],
        retry=RetryPolicy(base_delay=0, max_delay=0),
    )
    await restarted.run(row["id"])
    await restarted.run(row["id"])
    detail = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("emp"))
    journal = detail.json()["execution"]
    assert journal["status"] == "succeeded", journal
    assert journal["steps"][0]["key"] == first.json()["steps"][0]["key"]
    assert len(c["store"].snapshot(c["tenant"])["users"]) == 3
    async with c["service"].connection() as conn:
        after = await (
            await conn.execute(
                "SELECT * FROM execution_authorizations WHERE request_id=%s", (row["id"],)
            )
        ).fetchone()
    assert after == before
    async with c["service"].connection() as conn:
        saved = await c["service"].row(conn, row["id"], c["subjects"]["emp"])
    plan = c["service"].cipher.open(saved["execution_payload"], c["tenant"], row["id"])
    grant = c["service"].cipher.open_grant(
        before["credential"], tenant=c["tenant"], request_id=row["id"], plan_hash=row["plan_hash"]
    )
    from core.tools.gateway import HttpToolGateway

    gateway = HttpToolGateway(
        "http://provider",
        "Bearer service",
        c["provider"],
        authorizer=CallAuthorizer("isolated-grant-secret"),
    )
    gateway.bind(grant, plan, journal)
    step, entry = plan.ordered_steps()[0], journal["steps"][0]
    payload = dict(step.arguments)
    with pytest.raises(GrantError, match="arguments_mismatch"):
        await gateway.call(step, {**payload, "username": "other-target"}, entry["key"])
    with pytest.raises(GrantError, match="step_mismatch"):
        await gateway.call(step.model_copy(update={"id": "unapproved"}), payload, entry["key"])
    headers = gateway._headers(entry["key"], step, payload)
    before_state = c["store"].snapshot(c["tenant"])
    for _ in range(2):
        replay = await c["provider"].post("/v1/identity/users", json=payload, headers=headers)
        assert replay.status_code == 201 and replay.headers["Idempotency-Replayed"] == "true"
    assert c["store"].snapshot(c["tenant"]) == before_state
    for changed, changed_headers in (
        ({**payload, "username": "other-target"}, headers),
        (payload, {**headers, "Idempotency-Key": "other-key"}),
    ):
        rejected = await c["provider"].post(
            "/v1/identity/users", json=changed, headers=changed_headers
        )
        assert rejected.status_code == 403
    for field, value in (
        ("tenant", "another"),
        ("request_id", str(uuid4())),
        ("plan_hash", "another"),
    ):
        bound = dict(tenant=c["tenant"], request_id=row["id"], plan_hash=row["plan_hash"])
        bound[field] = value
        with pytest.raises(ValueError):
            c["service"].cipher.open_grant(before["credential"], **bound)


async def test_real_http_compensation_uses_source_receipt_and_service_identity(closed, monkeypatch):
    c = closed
    row = await submit(c, count=1)
    original = c["provider"].post

    async def mailbox_failure(url, **kwargs):
        if str(url).endswith("/v1/identity/mailboxes"):
            kwargs["params"] = {"fault": "domain_policy"}
        return await original(url, **kwargs)

    monkeypatch.setattr(c["provider"], "post", mailbox_failure)
    await c["client"].post(
        f"/v1/approval-requests/{row['id']}/decision", json=decision(row), headers=auth("lead")
    )
    response = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/execute", headers=auth("lead")
    )
    assert response.status_code == 200 and response.json()["status"] == "compensated", response.text
    state = c["store"].snapshot(c["tenant"])
    assert len(state["users"]) == 1 and next(iter(state["users"].values()))["active"] is False
    logs = c["store"].oplog(c["tenant"], limit=500)["items"]
    undo = [item for item in logs if item["operation"] == "saga.compensate"]
    assert len(undo) == 1 and undo[0]["actor"] == "service"


async def test_scope_before_101_other_department_updates_and_old_trace(closed):
    c = closed
    mine = await submit(c)
    peer = await submit(c, who="peer")
    backend = await submit(c, who="back_emp", department="back")
    trace_id = uuid4().hex
    traces = TraceStore(c["service"].url)
    await traces.ensure(trace_id, c["subjects"]["emp"], mine["id"], "approval.submit")
    async with c["service"].connection() as conn:
        saved = await c["service"].row(conn, backend["id"], c["subjects"]["back_emp"])
    plan = c["service"].cipher.open(saved["execution_payload"], c["tenant"], backend["id"])

    async def prepared():
        return PreparedApproval(saved["snapshot"], plan)

    for _ in range(101):
        await c["service"].create(
            PlanningRequest(text=TEXT, today=TODAY),
            c["subjects"]["back_emp"],
            uuid4().hex,
            prepared,
        )
    response = await c["client"].get("/v1/approval-requests", headers=auth("lead"))
    assert {item["id"] for item in response.json()["items"]} == {mine["id"], peer["id"]}
    for who in ("other", "back_emp", "plain_finance"):
        response = await c["client"].get(f"/v1/approval-requests/{mine['id']}", headers=auth(who))
        assert response.status_code == 404, (who, response.text)
    response = await c["client"].get(f"/v1/traces/{trace_id}", headers=auth("lead"))
    assert response.status_code == 200 and response.json()["request_id"] == mine["id"]
    assert (
        await c["client"].get(f"/v1/traces/{trace_id}", headers=auth("other"))
    ).status_code == 404
    for row in (mine, peer):
        response = await c["client"].post(
            f"/v1/approval-requests/{row['id']}/decision", json=decision(row), headers=auth("lead")
        )
        assert response.status_code == 200
    history = await c["client"].get(
        "/v1/memory/history", params={"department_id": "front"}, headers=auth("emp")
    )
    assert [item["request_id"] for item in history.json()["items"]] == [mine["id"]]
    audits = await c["client"].get("/v1/audit/chain", headers=auth("lead"))
    assert {item["request_id"] for item in audits.json()["items"]} == {mine["id"], peer["id"]}


async def test_invalid_target_department_resource_and_missing_qualified_candidate(closed):
    c = closed
    row = await submit(c)
    for changes, expected in (
        ({"department_id": "unknown"}, "request_department_unknown"),
        ({"department_id": "back"}, "request_department_forbidden"),
        (
            {"department_id": "front", "repo_id": c["refs"]["back", "repo_id"]},
            "request_resource_forbidden_or_unknown",
        ),
    ):
        facts = {
            **row["snapshot"]["facts"],
            "employees": [{"name": "New Person", "username": "newperson"}],
            "quantity": 1,
            **changes,
        }
        # Use the server validator on untrusted references, before any preview or approval.
        with pytest.raises(Exception) as exc:
            await c["service"].validate_request_facts(c["subjects"]["emp"], facts)
        assert exc.value.detail == expected
        with pytest.raises(Exception) as rejected:
            await freeze_legacy_request(
                c, {"text": TEXT, "today": TODAY.isoformat(), "facts": facts}
            )
        assert rejected.value.status == 403 and rejected.value.detail == expected
    high = await submit(c, amount=200000)
    identities = [
        item.model_copy(update={"active": False}) if item.user_id == "finance" else item
        for item in c["holder"][0].auth_credentials
    ]
    c["holder"][0] = c["holder"][0].model_copy(update={"auth_credentials": identities})
    response = await c["client"].get(f"/v1/approval-requests/{high['id']}", headers=auth("emp"))
    assert response.json()["routing_status"] == "pending_assignment"
    assert (
        await c["client"].post(
            f"/v1/approval-requests/{high['id']}/decision",
            json=decision(high),
            headers=auth("lead"),
        )
    ).status_code == 403
    # An is_lead directory flag alone grants no approval role.
    identities = [
        item.model_copy(update={"role": "employee", "roles": [], "managed_departments": []})
        if item.user_id in {"lead", "finance", "limited"}
        else item
        for item in c["holder"][0].auth_credentials
    ]
    c["holder"][0] = c["holder"][0].model_copy(update={"auth_credentials": identities})
    response = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("emp"))
    assert response.json()["routing_status"] == "pending_assignment"


async def test_expired_persisted_grant_and_opa_outage_do_not_write(closed):
    c = closed
    row = await submit(c)
    await c["client"].post(
        f"/v1/approval-requests/{row['id']}/decision", json=decision(row), headers=auth("lead")
    )
    c["provider"]._transport = DropOneResponse(c["provider"]._transport)
    c["jobs"].retry = RetryPolicy(base_delay=0.05, max_delay=0.05, max_inline_delay=0)
    first = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/execute", headers=auth("lead")
    )
    assert first.json()["status"] == "retry_waiting"
    before = c["store"].snapshot(c["tenant"])
    async with c["service"].connection() as conn:
        saved = await (
            await conn.execute(
                "SELECT * FROM execution_authorizations WHERE request_id=%s", (row["id"],)
            )
        ).fetchone()
        grant = c["service"].cipher.open_grant(
            saved["credential"],
            tenant=c["tenant"],
            request_id=row["id"],
            plan_hash=row["plan_hash"],
        )
        # Explicit corruption/expiry fault injection, never used to make a business request pass.
        expired = grant.model_copy(
            update={
                "issued_at": (datetime.now(UTC) - timedelta(hours=2)).isoformat(),
                "expires_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
            }
        )
        await conn.execute(
            "UPDATE execution_authorizations SET credential=%s WHERE request_id=%s",
            (c["service"].cipher.seal_grant(expired), row["id"]),
        )
    await asyncio.sleep(0.08)
    await c["jobs"].run(row["id"])
    assert c["store"].snapshot(c["tenant"]) == before

    job = await c["client"].get(
        f"/v1/approval-requests/{row['id']}/background", headers=auth("lead")
    )
    assert job.json()["job"]["status"] == "blocked"
    assert job.json()["job"]["last_error"] == "execution_grant_invalid_or_expired"
    bad_policy = PolicyClient("http://127.0.0.1:1", timeout=0.1)
    c["service"].policy = bad_policy
    try:
        response = await c["client"].post(
            f"/v1/approval-requests/{row['id']}/execute", headers=auth("lead")
        )
        assert response.status_code in {403, 503}
    finally:
        await bad_policy.aclose()
    assert c["store"].snapshot(c["tenant"]) == before


@pytest.mark.parametrize("failure", ["undefined", "invalid_type", "contradiction", "http_error"])
async def test_actual_opa_faults_close_actual_decision_route(closed, opa_server, failure):
    c = closed
    row = await submit(c, count=1)
    package = "closure_test_" + uuid4().hex
    path = "/v1/data/" + package
    payloads = {
        "invalid_type": {"allow": "true", "reason": "invalid"},
        "contradiction": {"allow": True, "reason": "invalid", "disposition": "deny"},
    }
    async with httpx.AsyncClient(base_url=opa_server, trust_env=False) as opa:
        if failure in payloads:
            created = await opa.put(path, json={"decision": payloads[failure]})
            assert created.status_code == 204
        policy = PolicyClient(
            opa_server,
            decision_path="/v1/compile" if failure == "http_error" else path + "/decision",
        )
        c["service"].policy = policy
        before = c["store"].snapshot(c["tenant"])
        try:
            response = await c["client"].post(
                f"/v1/approval-requests/{row['id']}/decision",
                headers=auth("lead"),
                json=decision(row),
            )
            assert response.status_code == 403, response.text
            async with c["service"].connection() as conn:
                saved = await c["service"].row(conn, row["id"], c["subjects"]["emp"])
                assert saved["decision"] is None
            assert c["store"].snapshot(c["tenant"]) == before
        finally:
            c["service"].policy = c["policy"]
            await policy.aclose()
            if failure in payloads:
                await opa.delete(path)


async def test_multirole_self_mentor_and_cross_tenant_cannot_sign_or_read(closed):
    c = closed
    row = await submit(c, count=1)
    config = c["holder"][0]
    foreign = config.auth_credentials[2].model_copy(
        update={
            "tenant": "foreign-" + uuid4().hex,
            "token_sha256": hashlib.sha256(b"foreign").hexdigest(),
        }
    )
    c["holder"][0] = config.model_copy(
        update={
            "auth_credentials": [
                item.model_copy(update={"roles": ["team_lead", "finance", "security_admin"]})
                if item.user_id == "emp"
                else item
                for item in config.auth_credentials
            ]
            + [foreign]
        }
    )
    denied = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/decision", headers=auth("emp"), json=decision(row)
    )
    assert denied.status_code == 403 and denied.json()["detail"] == "self_approval_forbidden"
    assert (
        await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("foreign"))
    ).status_code == 404
    listing = await c["client"].get("/v1/approval-requests", headers=auth("foreign"))
    assert listing.status_code == 200 and listing.json()["items"] == []
    organization = OrganizationService(MemoryService(c["service"]))
    original = await organization.get(c["subjects"]["admin"])
    await organization.put(
        c["subjects"]["admin"],
        OrganizationWrite(
            expected_version=original["version"],
            departments=original["departments"],
            members=[
                {**member, "mentor_id": "peer"} if member["id"] == "emp" else member
                for member in original["members"]
            ],
            systems=original["systems"],
        ),
    )
    response = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/decision", headers=auth("peer"), json=decision(row)
    )
    assert response.status_code in {403, 404}
    assert not c["store"].snapshot(c["tenant"])["users"]


async def test_missing_organization_and_no_supervisor_are_explicit(closed):
    c = closed
    row = await submit(c, count=1)
    organization = OrganizationService(MemoryService(c["service"]))
    current = await organization.get(c["subjects"]["admin"])
    await organization.put(
        c["subjects"]["admin"],
        OrganizationWrite(expected_version=current["version"], departments=current["departments"]),
    )
    detail = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("emp"))
    assert detail.status_code == 200 and detail.json()["routing_status"] == "pending_assignment"
    with pytest.raises(Exception) as rejected:
        await freeze_legacy_request(
            c,
            {
                "text": TEXT,
                "today": TODAY.isoformat(),
                "facts": {
                    **row["snapshot"]["facts"],
                    "employees": [{"name": "New Person", "username": "newperson"}],
                },
            },
        )
    assert rejected.value.status == 403


async def test_provider_checks_parent_scope_current_policy_and_revocation(closed):
    c = closed
    row = await submit(c, count=1)
    await c["client"].post(
        f"/v1/approval-requests/{row['id']}/decision", json=decision(row), headers=auth("lead")
    )
    executed = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/execute", headers=auth("lead")
    )
    assert executed.status_code == 200 and executed.json()["status"] == "succeeded"
    entry = executed.json()["steps"][0]
    async with c["service"].connection() as conn:
        saved = await c["service"].row(conn, row["id"], c["subjects"]["emp"])
        parent = await (
            await conn.execute(
                "SELECT * FROM execution_authorizations WHERE request_id=%s", (row["id"],)
            )
        ).fetchone()
    plan = c["service"].cipher.open(saved["execution_payload"], c["tenant"], row["id"])
    step = plan.ordered_steps()[0]
    original = dict(
        tenant=c["tenant"],
        request_id=row["id"],
        parent_request_id=row["id"],
        plan_hash=row["plan_hash"],
        step_id=step.id,
        operation=step.operation,
        arguments=dict(step.arguments),
        idempotency_key=entry["key"],
        policy_version="caseflow.authz.v2",
        approved_by="lead",
        expires_at=parent["expires_at"].timestamp(),
    )
    signer = CallAuthorizer("isolated-grant-secret")
    before = c["store"].snapshot(c["tenant"])
    for change in (
        {"tenant": "another"},
        {"request_id": str(uuid4())},
        {"plan_hash": "another"},
        {"parent_request_id": str(uuid4())},
        {"step_id": "unapproved"},
        {"approved_by": "hr"},
        {"policy_version": "unapproved"},
        {"expires_at": (datetime.now(UTC) - timedelta(seconds=1)).timestamp()},
    ):
        token = signer.issue(**{**original, **change})
        response = await c["provider"].post(
            "/v1/identity/users",
            json=dict(step.arguments),
            headers={
                **auth("service"),
                "Idempotency-Key": entry["key"],
                "X-Caseflow-Call-Authorization": token,
            },
        )
        assert response.status_code == 403, (change, response.text)
    token = signer.issue(**original)
    headers = {
        **auth("service"),
        "Idempotency-Key": entry["key"],
        "X-Caseflow-Call-Authorization": token,
    }
    config = c["holder"][0]
    c["holder"][0] = config.model_copy(
        update={"opa_url": "http://127.0.0.1:1", "opa_timeout_s": 0.1}
    )
    unavailable = await c["provider"].post(
        "/v1/identity/users", json=dict(step.arguments), headers=headers
    )
    assert unavailable.status_code == 503
    c["holder"][0] = config
    async with httpx.AsyncClient(base_url=config.opa_url, trust_env=False) as opa:
        module = "/v1/policies/revoke_" + uuid4().hex
        changed = await opa.put(
            module,
            content="""package caseflow.authz
import rego.v1
_hard_deny if { input.action == "approval.decide"; input.user.id == "lead" }
""",
            headers={"Content-Type": "text/plain"},
        )
        assert changed.status_code == 200, changed.text
        try:
            tightened = await c["provider"].post(
                "/v1/identity/users", json=dict(step.arguments), headers=headers
            )
            assert tightened.status_code == 403, tightened.text
        finally:
            await opa.delete(module)
    await set_inactive(c, "lead")
    revoked = await c["provider"].post(
        "/v1/identity/users", json=dict(step.arguments), headers=headers
    )
    assert revoked.status_code == 403
    assert c["store"].snapshot(c["tenant"]) == before


async def test_legacy_job_missing_parent_grant_is_not_silently_upgraded(closed, monkeypatch):
    from core.tools.execution import ExecutionService

    c = closed
    row = await submit(c, count=1)
    await c["client"].post(
        f"/v1/approval-requests/{row['id']}/decision", headers=auth("lead"), json=decision(row)
    )

    async def crash(*args):
        raise RuntimeError("after durable consent")

    with monkeypatch.context() as patch:
        patch.setattr(ExecutionService, "run_prepared", crash)
        with pytest.raises(RuntimeError, match="after durable consent"):
            await c["client"].post(
                f"/v1/approval-requests/{row['id']}/execute", headers=auth("lead")
            )
    # Schema compatibility fault: emulate a pre-grant task. No business data is inserted.
    async with c["service"].connection() as conn:
        await conn.execute("DELETE FROM execution_authorizations WHERE request_id=%s", (row["id"],))
    await c["jobs"].run(row["id"])
    job = await c["client"].get(
        f"/v1/approval-requests/{row['id']}/background", headers=auth("lead")
    )
    assert job.json()["job"]["status"] == "blocked"
    assert job.json()["job"]["last_error"] == "legacy_background_reauthorization_required"
    assert not c["store"].snapshot(c["tenant"])["users"]
