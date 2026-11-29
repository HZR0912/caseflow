"""真实 PostgreSQL、并发 HTTP 和进程重启验证；不以测试替身证明持久化。"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from uuid import uuid4

import httpx
import psycopg
import pytest
from apps.mockcorp.models import MockSettings
from apps.mockcorp.service import MockCorp
from apps.mockcorp.store import PostgresStore

from tests.test_p0_p1_http_closure import closed, opa_server  # noqa: F401 -- shared real-service fixtures

pytestmark = pytest.mark.integration


@pytest.fixture
def postgres_context(supplier_connections):
    url = os.getenv("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL required for real PostgreSQL integration")
    settings = MockSettings(_env_file=None, faults_enabled=True, fault_delay_s=0.01)
    store = PostgresStore(url, settings, pool=supplier_connections)
    tenant = "mockcorp-test-" + uuid4().hex
    store.health()
    try:
        yield tenant, store, MockCorp(store, settings)
    finally:
        with psycopg.connect(store.url) as conn:
            conn.execute("DELETE FROM mockcorp_oplog WHERE tenant = %s", (tenant,))
            conn.execute("DELETE FROM mockcorp_state WHERE tenant = %s", (tenant,))


def test_concurrent_replay_is_one_committed_effect(postgres_context):
    tenant, store, service = postgres_context
    body = {"item": "editor", "quantity": 1, "unit_price_cents": 100}

    def purchase(_):
        return service.execute(tenant, "money.create_order", body, key="same")

    with ThreadPoolExecutor(max_workers=8) as pool:
        replies = list(pool.map(purchase, range(8)))
    assert all(r.status == 201 and r.body == replies[0].body for r in replies)
    assert sum(r.headers["Idempotency-Replayed"] == "false" for r in replies) == 1
    state = store.snapshot(tenant)
    assert len(state["orders"]) == 1
    assert state["balance_cents"] == 99_900
    with psycopg.connect(store.url) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM mockcorp_receipts WHERE tenant=%s", (tenant,)
            ).fetchone()[0]
            == 1
        )


def test_concurrent_different_keys_cannot_overspend(postgres_context):
    tenant, store, service = postgres_context

    def purchase(index):
        return service.execute(
            tenant,
            "money.create_order",
            {"item": "editor", "quantity": 1, "unit_price_cents": 75_000},
            key=str(index),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(purchase, range(2)))
    assert sorted(r.status for r in replies) == [201, 409]
    assert store.snapshot(tenant)["balance_cents"] == 25_000
    assert len(store.snapshot(tenant)["orders"]) == 1


def test_dry_run_and_exception_rollback_leave_no_rows(postgres_context):
    tenant, store, service = postgres_context
    response = service.execute(
        tenant,
        "identity.create_user",
        {"username": "preview", "display_name": "Preview"},
        key="preview",
        dry_run=True,
    )
    assert response.status == 200

    def fail(state, receipt):
        state["balance_cents"] = -100
        raise RuntimeError("failure before commit")

    with pytest.raises(RuntimeError):
        store.transact(tenant, "failure", fail, operation="identity.explode", actor="tester")
    with psycopg.connect(store.url) as conn:
        # 业务与幂等收据必须无残留；日志表则**应当**留下记录（ADR-0004）。
        for table in ("mockcorp_state", "mockcorp_receipts"):
            assert (
                conn.execute(f"SELECT count(*) FROM {table} WHERE tenant=%s", (tenant,)).fetchone()[
                    0
                ]
                == 0
            )
        failures = conn.execute(
            "SELECT operation, outcome, status_code, error_code, actor "
            "FROM mockcorp_oplog WHERE tenant=%s ORDER BY id",
            (tenant,),
        ).fetchall()
    # 两条：dry_run 那次预演 + 抛异常那次。原先只断言一条，是因为把"预演不留痕"
    # 和"失败留痕"混为一谈——ADR-0004 明确写了预演要留日志。
    assert failures == [
        ("identity.create_user", "dry_run", 200, None, None),
        ("identity.explode", "error", 500, "internal_error", "tester"),
    ]


def test_oplog_persists_across_connections_and_replays(postgres_context):
    tenant, store, service = postgres_context
    body = {"item": "editor", "quantity": 1, "unit_price_cents": 100}
    first = service.execute(tenant, "money.create_order", body, key="log", actor="alice")
    assert first.status == 201
    replay = MockCorp(PostgresStore(store.url, store.settings), store.settings).execute(
        tenant, "money.create_order", body, key="log", actor="alice"
    )
    assert replay.headers["Idempotency-Replayed"] == "true"

    page = store.oplog(tenant)
    committed, replayed = page["items"]
    assert committed["outcome"] == "committed" and committed["replayed"] is False
    assert replayed["outcome"] == "committed" and replayed["replayed"] is True
    assert committed["result_id"] == replayed["result_id"]
    assert committed["actor"] == "alice"
    assert page["next_after_id"] is None


def test_partial_success_survives_new_store(postgres_context):
    tenant, store, service = postgres_context

    def perform(operation, payload, key=None, **options):
        return service.execute(tenant, operation, payload, key=key or uuid4().hex, **options)

    user = perform("identity.create_user", {"username": "alice", "display_name": "Alice"}).body[
        "result"
    ]
    project = perform("ticket.create_project", {"key": "TEST", "name": "Test"}).body["result"]
    tickets = [
        perform(
            "ticket.create_ticket",
            {"project_id": project["id"], "title": str(i), "assignee_id": None},
        ).body["result"]
        for i in range(4)
    ]
    body = {"ticket_ids": [t["id"] for t in tickets], "user_id": user["id"]}
    first = perform("ticket.assign_tickets", body, key="partial", fault="partial_success")
    assert first.status == 207
    other = MockCorp(PostgresStore(store.url, store.settings), store.settings)
    replay = other.execute(tenant, "ticket.assign_tickets", body, key="partial")
    assert replay.body == first.body
    assert replay.headers["Idempotency-Replayed"] == "true"
    assert (
        sum(t["assignee_id"] == user["id"] for t in store.snapshot(tenant)["tickets"].values()) == 2
    )


@contextmanager
def live_server(environment):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryFile() as log:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "apps.mockcorp.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--no-access-log",
            ],
            env=environment,
            stdout=log,
            stderr=log,
        )
        try:
            ready = False
            with httpx.Client(timeout=0.5, trust_env=False) as client:
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        break
                    try:
                        if client.get(base + "/healthz").status_code == 200:
                            ready = True
                            break
                    except httpx.HTTPError:
                        pass
                    time.sleep(0.1)
            if not ready:
                log.seek(0)
                pytest.fail(
                    "MockCorp failed to start: " + log.read().decode(errors="replace")[-2000:]
                )
            yield base
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)


async def test_http_timeout_then_process_restart_replays_original_result(closed):  # noqa: F811
    from core.jobs.service import BackgroundJobs
    from core.tools.execution import RetryPolicy

    from tests.test_p0_p1_http_closure import auth, decision, submit

    c = closed
    row = await submit(c, amount=100, count=1)
    response = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/decision", json=decision(row), headers=auth("lead")
    )
    assert response.status_code == 200
    config = c["holder"][0]
    environment = {
        **os.environ,
        "DATABASE_URL": c["service"].url,
        "AUTH_CREDENTIALS": json.dumps(
            [item.model_dump(mode="json") for item in config.auth_credentials]
        ),
        "EXECUTION_ENCRYPTION_KEY": config.execution_encryption_key.get_secret_value(),
        "PROVIDER_SERVICE_IDENTITY": config.provider_service_identity.get_secret_value(),
        "MOCKCORP_PROVIDER_GRANT_SECRET": config.provider_grant_secret.get_secret_value(),
        "OPA_URL": config.opa_url,
        "MOCKCORP_FAULTS_ENABLED": "true",
        "MOCKCORP_FAULT_DELAY_S": "2",
        "ENV": "test",
    }
    with live_server(environment) as base:
        c["holder"][0] = config.model_copy(update={"mockcorp_url": base})
        async with httpx.AsyncClient(base_url=base, trust_env=False) as provider_client:
            original = provider_client.post

            async def lose_order_response(url, **kwargs):
                if str(url).endswith("/v1/money/orders"):
                    kwargs.update(params={"fault": "timeout_after_commit"}, timeout=0.15)
                return await original(url, **kwargs)

            provider_client.post = lose_order_response
            c["jobs"].provider_client = provider_client
            c["jobs"].retry = RetryPolicy(base_delay=0.05, max_delay=0.05, max_inline_delay=0)
            first = await c["client"].post(
                f"/v1/approval-requests/{row['id']}/execute", headers=auth("lead")
            )
            assert first.status_code == 200 and first.json()["status"] == "retry_waiting", (
                first.text
            )
            deadline = time.monotonic() + 5
            while not c["store"].snapshot(c["tenant"])["orders"] and time.monotonic() < deadline:  # noqa: ASYNC110 -- bounded external commit polling
                await asyncio.sleep(0.05)
            state = c["store"].snapshot(c["tenant"])
            assert len(state["orders"]) == 1
            original_id = next(iter(state["orders"]))
    # live_server kills the provider process while its response is still delayed.
    with live_server(environment) as base:
        c["holder"][0] = config.model_copy(update={"mockcorp_url": base})
        async with httpx.AsyncClient(base_url=base, trust_env=False) as provider_client:
            restarted = BackgroundJobs(
                c["service"],
                lambda: c["holder"][0],
                provider_client=provider_client,
                retry=RetryPolicy(base_delay=0, max_delay=0),
            )
            await restarted.run(row["id"])
            await restarted.run(row["id"])
            result = await c["client"].get(
                f"/v1/approval-requests/{row['id']}", headers=auth("emp")
            )
            journal = result.json()["execution"]
            assert journal["status"] == "succeeded", json.dumps(journal)
            order = next(
                item for item in journal["steps"] if item["operation"] == "money.create_order"
            )
            assert order["result"]["id"] == original_id
            assert any(event.get("replayed") for event in order["events"])
            state = c["store"].snapshot(c["tenant"])
            assert len(state["orders"]) == 1 and state["balance_cents"] == 9999900
            inspection = await provider_client.get("/v1/state", headers=auth("security"))
            assert inspection.status_code == 200 and inspection.json() == state


async def test_actual_worker_process_kill_and_restart_keeps_original_grant(closed, monkeypatch):  # noqa: F811
    from core.tools.execution import ExecutionService

    from tests.test_p0_p1_http_closure import auth, decision, submit

    c = closed
    row = await submit(c, count=1)
    approved = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/decision", json=decision(row), headers=auth("lead")
    )
    assert approved.status_code == 200

    async def crash_before_first_call(*args):
        raise RuntimeError("after consent commit")

    with monkeypatch.context() as patch:
        patch.setattr(ExecutionService, "run_prepared", crash_before_first_call)
        with pytest.raises(RuntimeError, match="after consent commit"):
            await c["client"].post(
                f"/v1/approval-requests/{row['id']}/execute", headers=auth("lead")
            )
    async with c["service"].connection() as conn:
        original_grant = await (
            await conn.execute(
                "SELECT * FROM execution_authorizations WHERE request_id=%s", (row["id"],)
            )
        ).fetchone()
    config = c["holder"][0]
    environment = {
        **os.environ,
        "ENV": "test",
        "DATABASE_URL": c["service"].url,
        "AUTH_CREDENTIALS": json.dumps(
            [item.model_dump(mode="json") for item in config.auth_credentials]
        ),
        "EXECUTION_ENCRYPTION_KEY": config.execution_encryption_key.get_secret_value(),
        "PROVIDER_SERVICE_IDENTITY": config.provider_service_identity.get_secret_value(),
        "PROVIDER_GRANT_SECRET": config.provider_grant_secret.get_secret_value(),
        "MOCKCORP_PROVIDER_GRANT_SECRET": config.provider_grant_secret.get_secret_value(),
        "OPA_URL": config.opa_url,
        "MOCKCORP_FAULTS_ENABLED": "true",
        "MOCKCORP_FAULT_DELAY_S": "10",
        "OBSERVATION_ENABLED": "false",
    }
    bootstrap = """
import asyncio,contextlib,os,sys
import httpx
from core.jobs.worker import startup,shutdown,resume_execution
async def run():
    ctx={}
    await startup(ctx)
    # Queue delivery is independently covered by real Redis tests. Exercise the
    # production startup and delivery handler here, including real HTTP writes.
    ctx["refill"].cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await ctx["refill"]
    if os.environ.get("LOSE_RESPONSE") == "1":
        original=httpx.AsyncClient.post
        async def fault(client,url,**kwargs):
            if str(url).endswith("/v1/identity/users"):
                kwargs["params"]={"fault":"timeout_after_commit"}
            return await original(client,url,**kwargs)
        httpx.AsyncClient.post=fault
    try:
        for _ in range(80):
            if sys.argv[1] in await ctx["jobs"].due():
                await resume_execution(ctx,sys.argv[1])
                break
            await asyncio.sleep(0.5)
        else:
            raise RuntimeError("durable retry deadline did not become due")
    finally:
        await shutdown(ctx)
factory=asyncio.SelectorEventLoop if sys.platform=="win32" else asyncio.new_event_loop
with asyncio.Runner(loop_factory=factory) as runner:
    runner.run(run())
"""
    with live_server(environment) as base, tempfile.TemporaryFile() as log:
        environment["MOCKCORP_URL"] = base
        first = await asyncio.to_thread(
            subprocess.Popen,
            [sys.executable, "-c", bootstrap, row["id"]],
            env={**environment, "LOSE_RESPONSE": "1"},
            stdout=log,
            stderr=log,
        )
        try:
            for _ in range(200):
                if c["store"].snapshot(c["tenant"])["users"]:
                    break
                assert first.poll() is None, "worker exited before real provider commit"
                await asyncio.sleep(0.05)
            else:
                pytest.fail("worker did not commit its first approved step")
        finally:
            if first.poll() is None:
                first.kill()
            first.wait(timeout=10)
        resumed = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", bootstrap, row["id"]],
            env={**environment, "LOSE_RESPONSE": "0"},
            stdout=log,
            stderr=log,
            timeout=45,
        )
        log.seek(0)
        assert resumed.returncode == 0, log.read().decode(errors="replace")[-2000:]
    async with c["service"].connection() as conn:
        final_grant = await (
            await conn.execute(
                "SELECT * FROM execution_authorizations WHERE request_id=%s", (row["id"],)
            )
        ).fetchone()
    assert final_grant == original_grant
    detail = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("emp"))
    journal = detail.json()["execution"]
    assert journal["status"] == "succeeded", journal
    assert journal["steps"][0]["attempts"] == 2
    assert any(event.get("replayed") for event in journal["steps"][0]["events"])
    state = c["store"].snapshot(c["tenant"])
    assert len(state["users"]) == len(state["mailboxes"]) == 1
