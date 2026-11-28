"""Real Edge acceptance for procurement manual closure after a supplier timeout."""

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest

from tests.t14_paid_allocation_browser import save, signal
from tests.t15_allocation_unknown_browser import BIND, SupplierProxy, seed_personnel
from tests.test_authorization_closure import _opa_binary
from tests.test_p0_p1_http_closure import auth, closed
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[1]
OS_KEYS = (
    "SYSTEMROOT",
    "WINDIR",
    "PATH",
    "COMSPEC",
    "PATHEXT",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMDATA",
    "LOCALAPPDATA",
    "USERPROFILE",
    "APPDATA",
    "HOME",
    "HOMEDRIVE",
    "HOMEPATH",
    "SYSTEMDRIVE",
    "NUMBER_OF_PROCESSORS",
    "OS",
    "PROCESSOR_ARCHITECTURE",
    "TEMP",
    "TMP",
)
LOOPBACK = "127.0.0.1"


def os_env():
    return {key: os.environ[key] for key in OS_KEYS if key in os.environ}


def port():
    with socket.socket() as sock:
        sock.bind((LOOPBACK, 0))
        return sock.getsockname()[1]


@contextmanager
def running(args, *, cwd, env, log):
    assert not (cwd / ".env").exists(), "service process requires a .env-free cwd"
    with (
        log.open("wb") as stream,
        subprocess.Popen(args, cwd=cwd, env=env, stdout=stream, stderr=subprocess.STDOUT) as proc,
    ):
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)


@pytest.fixture(scope="module")
def opa_server(tmp_path_factory):
    binary = _opa_binary()
    assert binary, "real OPA is required"
    work = tmp_path_factory.mktemp("t16-opa")
    address = f"{LOOPBACK}:{port()}"
    origin = f"http://{address}"
    with (
        running(
            [binary, "run", "--server", f"--addr={address}", str(ROOT / "policies")],
            cwd=work,
            env=os_env(),
            log=work / "opa.log",
        ) as proc,
        httpx.Client(trust_env=False, timeout=0.3) as http,
    ):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            assert proc.poll() is None, f"OPA exited; inspect {work}"
            try:
                if http.get(origin + "/health").status_code == 200:
                    yield origin
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        pytest.fail(f"OPA startup timeout; inspect {work}")


def server_env(config, supplier_origin):
    return {
        **os_env(),
        "PYTHONPATH": str(ROOT),
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "NO_PROXY": "127.0.0.1,localhost,::1",
        "ENV": "test",
        "DATABASE_URL": config.database_url,
        "REDIS_URL": config.redis_url,
        "OPA_URL": config.opa_url,
        "AUTH_CREDENTIALS": json.dumps(
            [i.model_dump(mode="json") for i in config.auth_credentials]
        ),
        "EXECUTION_ENCRYPTION_KEY": config.execution_encryption_key.get_secret_value(),
        "PROVIDER_SERVICE_IDENTITY": config.provider_service_identity.get_secret_value(),
        "PROVIDER_GRANT_SECRET": config.provider_grant_secret.get_secret_value(),
        "MOCKCORP_PROVIDER_GRANT_SECRET": config.provider_grant_secret.get_secret_value(),
        "MOCKCORP_URL": supplier_origin,
        "MOCKCORP_TRANSPORT": "http",
        "MOCKCORP_CODE_SEAT_LIMIT": "1000",
        "PLANNING_PROVIDERS": "[]",
        "ASSISTANT_MODEL_ENABLED": "false",
        "ASSISTANT_BUDGET_USD": "0",
        "ASSISTANT_BUDGET_UNLIMITED": "false",
        "OBSERVATION_ENABLED": "false",
    }


RUNNER = (
    "import asyncio,sys; "
    "factory=asyncio.SelectorEventLoop if sys.platform=='win32' else asyncio.new_event_loop; "
    "runner=asyncio.Runner(loop_factory=factory); "
)


def serve(module, listen):
    return (
        RUNNER + "import uvicorn; server=uvicorn.Server(uvicorn.Config("
        f"'{module}:app',host='{LOOPBACK}',port={listen},loop='asyncio',log_level='info')); "
        "runner.run(server.serve())"
    )


async def healthy(http, proc, origin, output):
    async with asyncio.timeout(30):
        while True:
            assert proc.poll() is None, f"service exited; inspect {output}"
            try:
                if (await http.get(f"{origin}/healthz", timeout=1)).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.1)


def timeout_proxy(http, supplier_port, fault_seen):
    class ThirdBindTimeout(SupplierProxy):
        async def forward(self, protocol, writer, request, body):
            if (
                request.method == b"POST"
                and request.target == BIND.encode()
                and len(self.calls) == 2
                and not fault_seen
            ):
                fault_seen.append(True)
                # Hold past the gateway's 10s read deadline without delivering any bytes.
                await asyncio.sleep(12)
                return
            await super().forward(protocol, writer, request, body)

    return ThirdBindTimeout(http, supplier_port)


async def wait_detail(http, worker, request_id, status, output):
    async with asyncio.timeout(50):
        while True:
            assert worker.poll() is None, f"worker exited; inspect {output}"
            result = await http.get(f"/v1/approval-requests/{request_id}", headers=auth("hr"))
            assert result.status_code == 200
            row = result.json()
            if row["status"] == status:
                return row
            await asyncio.sleep(0.25)


async def supplier_state(c):
    tenant = c["tenant"]
    async with c["service"].connection() as conn, conn.transaction():
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        row = await (
            await conn.execute("SELECT state FROM mockcorp_state WHERE tenant=%s", (tenant,))
        ).fetchone()
        receipts = await (
            await conn.execute(
                "SELECT key,status_code,response FROM mockcorp_receipts "
                "WHERE tenant=%s ORDER BY key",
                (tenant,),
            )
        ).fetchall()
        ledger = await (
            await conn.execute(
                "SELECT * FROM mockcorp_ledger WHERE tenant=%s ORDER BY id", (tenant,)
            )
        ).fetchall()
        requests = await (
            await conn.execute(
                "SELECT id FROM approval_requests WHERE tenant=%s ORDER BY id", (tenant,)
            )
        ).fetchall()
    return {"state": row["state"], "receipts": receipts, "ledger": ledger, "requests": requests}


async def drive(c, http, worker, edge, output, proxy, fault_seen):
    original = await signal(output, edge, "original-approved")
    root, session = original["root"], original["session"]
    paid = await wait_detail(http, worker, root, "blocked", output)
    assert paid["procurement_result"]["status"] == "purchased_unassigned"
    [order] = paid["procurement_result"]["orders"]
    save(output / "original-approved-verified.json", {"order": order})

    batch_ids = []
    for index, recipient in enumerate(("emp", "lead", "peer"), start=1):
        batch = (await signal(output, edge, f"batch-{index}-approved"))["id"]
        batch_ids.append(batch)
        row = await wait_detail(
            http, worker, batch, "blocked" if index == 3 else "succeeded", output
        )
        frozen = row["snapshot"]["procurement"]
        assert frozen["allocation_order_id"] == order and frozen["total_cents"] == 0
        assert [item["person_id"] for item in frozen["assignments"]["ci-seat"]] == [recipient]
        if index == 3:
            [step] = row["execution"]["steps"]
            assert (step["operation"], step["outcome_unknown"], step["attempts"], step["code"]) == (
                "money.bind_seat",
                True,
                1,
                "procurement_allocation_outcome_unknown",
            )
        save(output / f"batch-{index}-approved-verified.json", {})

    await signal(output, edge, "pending-observed")
    before = await supplier_state(c)
    state = before["state"]
    assert list(state["orders"]) == [order]
    assert state["orders"][order]["quantity"] == 3
    assert len(state["seats"]) == 2
    assert state["balance_cents"] == 10000000 - 16500
    assert {str(row["id"]) for row in before["requests"]} == {root, *batch_ids}
    assert fault_seen == [True]
    assert [
        (row["method"], row["path"], row["forwarded"], row["status"]) for row in proxy.calls
    ] == [("POST", BIND, True, 201)] * 2
    save(output / "pending-observed-verified.json", {})

    assert await asyncio.to_thread(edge.wait, timeout=70) == 0, f"Edge failed; inspect {output}"
    after = await supplier_state(c)
    for field in before:
        unchanged = before[field] == after[field]
        assert unchanged, f"closure or refresh changed {field}"
    assert len(proxy.calls) == 2 and not proxy.errors
    return root, session, order, batch_ids, state


async def test_manual_closure_preserves_partial_delivery_in_edge(procurement):
    c = procurement
    config = c["holder"][0]
    db, redis = urlsplit(config.database_url), urlsplit(config.redis_url)
    assert db.hostname == LOOPBACK and db.port == 25432 and db.path.startswith("/caseflow_verify_")
    assert redis.hostname == LOOPBACK and redis.port == 26379
    assert (ROOT / "apps/web/dist/index.html").is_file(), "build actual UI before running Edge"
    node = shutil.which("node")
    assert node, "Node and installed Playwright are required"
    output = ROOT / "tmp" / "t16-edge" / uuid4().hex[:12]
    work = output / "runtime"
    work.mkdir(parents=True)
    print(f"T16 Edge evidence: {output}", flush=True)
    api_port, supplier_port = port(), port()
    origin, supplier_origin = (f"http://{LOOPBACK}:{p}" for p in (api_port, supplier_port))
    fault_seen = []
    async with (
        httpx.AsyncClient(trust_env=False) as upstream,
        httpx.AsyncClient(base_url=origin, trust_env=False, timeout=25) as http,
    ):
        proxy = timeout_proxy(upstream, supplier_port, fault_seen)
        server = await asyncio.start_server(proxy.handle, LOOPBACK, 0)
        async with server:
            proxy_origin = f"http://{LOOPBACK}:{server.sockets[0].getsockname()[1]}"
            env = server_env(config, proxy_origin)
            with ExitStack() as services:

                def launch(label, code):
                    return services.enter_context(
                        running(
                            [sys.executable, "-c", code],
                            cwd=work,
                            env=env,
                            log=output / f"{label}.log",
                        )
                    )

                supplier = launch("supplier", serve("apps.mockcorp.main", supplier_port))
                await healthy(upstream, supplier, supplier_origin, output)
                api = launch("api", serve("apps.api.main", api_port))
                await healthy(http, api, origin, output)
                worker = launch(
                    "worker",
                    RUNNER + "import logging; from core.jobs import worker; "
                    "logging.basicConfig(level=logging.INFO); runner.run(worker.main())",
                )
                # Confirm the seeded last recipient through the live API.
                await seed_personnel(SimpleNamespace(client=http))
                edge = services.enter_context(
                    running(
                        [node, str(ROOT / "scripts/t16_manual_closure_browser.mjs")],
                        cwd=work,
                        env={
                            **os_env(),
                            "TMP": str(work),
                            "TEMP": str(work),
                            "NO_PROXY": "127.0.0.1,localhost,::1",
                            "CASEFLOW_T16_BROWSER": json.dumps(
                                {"origin": origin, "output": str(output)}
                            ),
                        },
                        log=output / "edge.log",
                    )
                )
                root, session, order, batches, state = await drive(
                    c, http, worker, edge, output, proxy, fault_seen
                )
                report = {
                    "result": "passed",
                    "original": root,
                    "session": session,
                    "order": order,
                    "batches": batches,
                    "expected_seats": 3,
                    "delivered_seats": 2,
                    "unverified_seats": 1,
                    "balance_cents": state["balance_cents"],
                    "purchase_debit_cents": -16500,
                    "supplier_unchanged_after_closure": True,
                    "worker_pid": worker.pid,
                    "api_pid": api.pid,
                    "supplier_pid": supplier.pid,
                    "node_pid": edge.pid,
                }
    raw = (output / "network-and-result.json").read_text(encoding="utf-8")
    safe = "cf7:" not in raw
    assert safe, "browser evidence contains a raw receipt key"
    browser = json.loads(raw)
    assert browser["result"] == "passed" and browser["browser"]["channel"] == "msedge"
    assert (browser["original"], browser["session"], browser["order"], browser["batches"]) == (
        root,
        session,
        order,
        batches,
    )
    for name in ("pending-delivery", "assistant-closed", "reopened-closure"):
        for size in ("desktop", "mobile"):
            assert (output / f"{name}-{size}.png").stat().st_size > 0
    save(output / "summary.json", {**report, "browser": browser["browser"]})
