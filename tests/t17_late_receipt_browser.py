"""T17 real Edge readback against independent API, worker and supplier processes."""

import asyncio
import hashlib
import json
import os
import re
import shutil
import sys
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import psycopg
import pytest
from apps.api.settings import Settings
from apps.mockcorp.models import MockSettings
from apps.mockcorp.service import MockCorp
from apps.mockcorp.store import PostgresStore
from cryptography.fernet import Fernet
from psycopg.rows import dict_row

from tests.t14_paid_allocation_browser import save, signal
from tests.t15_allocation_unknown_browser import BIND, SupplierProxy, seed_personnel
from tests.t16_manual_closure_browser import (
    LOOPBACK,
    RUNNER,
    healthy,
    os_env,
    port,
    running,
    serve,
    server_env,
    wait_detail,
)
from tests.test_p0_p1_http_closure import auth
from tests.test_p7_completion_integration import post
from tests.test_p7_procurement_integration import decide
from tests.test_t14_paid_allocation_integration import batch_body
from tests.test_t16_manual_closure_integration import (
    REQUESTS,
    _assert_closure,
    _get,
    _submit_unassigned_seats,
)

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[1]
REASON = "第三席超时未核实，经核对按当前 2/3 人工结案"
NO_PROXY = "127.0.0.1,localhost,::1"
SUMMARY_KEYS = {
    "result",
    "browser",
    "original",
    "session",
    "order",
    "batches",
    "expected_seats",
    "delivered_at_closure",
    "unverified_at_closure",
    "currently_confirmed",
    "late_receipts_recorded",
    "supplier_delta",
    "screenshots",
    "processes",
}


def settings():
    assert not (Path.cwd() / ".env").exists() and not (ROOT / ".env").exists()
    db, redis = (urlsplit(os.environ[key]) for key in ("DATABASE_URL", "REDIS_URL"))
    assert (db.hostname, db.port) == (LOOPBACK, 25432)
    assert re.fullmatch(r"/caseflow_verify_[0-9a-f]{32}", db.path), "run via verify_integration"
    assert (redis.hostname, redis.port) == (LOOPBACK, 26379)
    assert os.environ["OPA_URL"] == "http://127.0.0.1:8181"
    tenant = "t17-" + uuid4().hex
    specs = {
        "emp": ("employee", []),
        "peer": ("employee", []),
        "lead": ("team_lead", []),
        "hr": ("hr", []),
        "admin": ("admin", []),
        "security": ("security_admin", ["provider.inspect_tenant", "assets.manage"]),
        "service": ("system_executor", []),
    }
    return tenant, Settings(
        _env_file=None,
        env="test",
        database_url=os.environ["DATABASE_URL"],
        redis_url=os.environ["REDIS_URL"],
        opa_url=os.environ["OPA_URL"],
        auth_credentials=[
            {
                "token_sha256": hashlib.sha256(actor.encode()).hexdigest(),
                "user_id": actor,
                "role": role,
                "tenant": tenant,
                "department_id": None if actor == "service" else "front",
                "managed_departments": ["front"]
                if role not in {"employee", "system_executor"}
                else [],
                "capabilities": caps,
            }
            for actor, (role, caps) in specs.items()
        ],
        execution_encryption_key=Fernet.generate_key().decode(),
        provider_service_identity="service",
        provider_grant_secret=uuid4().hex,
        planning_providers=[],
    )


def public_json(response):
    assert response.status_code == 200, f"Unexpected HTTP status {response.status_code}"
    value = response.json()
    clean = "cf7:" not in json.dumps(value)
    assert clean, "public response contained an internal execution key"
    return value


async def seed(tenant, config, http):
    provider = MockSettings(_env_file=None, initial_balance_cents=10000000, code_seat_limit=1000)
    supplier = MockCorp(PostgresStore(config.database_url, provider), provider)
    people = ("emp", "peer", "lead", "hr")
    public_json(
        await http.put(
            "/v1/memory/organization",
            headers=auth("admin"),
            json={
                "expected_version": 0,
                "departments": [{"id": "front", "name": "Front"}],
                "members": [
                    {"id": person, "department_id": "front", "is_lead": person == "lead"}
                    | ({"manager_id": "lead"} if person != "lead" else {})
                    for person in (*people, "security", "admin")
                ],
                "systems": [],
            },
        )
    )
    for person in people:
        user = supplier.execute(
            tenant,
            "identity.create_user",
            {"display_name": person, "username": "proc_" + person},
            key="t17-seed-" + person,
            actor="seed:isolated-test",
        )
        assert user.status == 201
        identity = user.body["result"]["id"]
        common = {"system": "money", "external_id": identity, "expected_version": 0}
        for resource, fields in (
            (
                "accounts",
                {
                    "identity_user_id": identity,
                    "department_id": "front",
                    "kind": "personnel",
                    "protected": False,
                },
            ),
            ("mappings", {"person_id": person}),
        ):
            public_json(
                await http.put(
                    f"/v1/assets/{resource}", headers=auth("security"), json=common | fields
                )
            )
    await seed_personnel(SimpleNamespace(client=http))
    return supplier


def late_proxy(upstream, supplier_port, held):
    class LateBind(SupplierProxy):
        async def forward(self, protocol, writer, request, body):
            if request.method != b"POST" or request.target != BIND.encode() or len(self.calls) != 2:
                await super().forward(protocol, writer, request, body)
                return
            assert not held, "third binding was repeated before release"
            held.update(json.loads(body))
            # Outlast the worker's 10s HTTP read deadline, not the supplier receipt barrier.
            await asyncio.sleep(12)

    return LateBind(upstream, supplier_port)


async def snapshot(config, tenant, root, batch):
    queries = {
        "state": "SELECT state FROM mockcorp_state WHERE tenant=%s",
        "ledger": "SELECT * FROM mockcorp_ledger WHERE tenant=%s ORDER BY id",
        "receipts": "SELECT * FROM mockcorp_receipts WHERE tenant=%s ORDER BY key",
        "oplog": "SELECT * FROM mockcorp_oplog WHERE tenant=%s ORDER BY id",
        "requests": "SELECT id,status,plan_hash FROM approval_requests WHERE tenant=%s ORDER BY id",
        "closure": "SELECT * FROM procurement_manual_closures WHERE tenant=%s AND request_id=%s",
        "late_count": (
            "SELECT count(*) AS total FROM procurement_late_receipts "
            "WHERE tenant=%s AND request_id=%s"
        ),
        "run": (
            "SELECT e.journal FROM execution_runs e JOIN approval_requests a ON a.id=e.request_id "
            "WHERE a.tenant=%s AND e.request_id=%s"
        ),
    }
    dsn = config.database_url.replace("postgresql+psycopg://", "postgresql://")
    async with await psycopg.AsyncConnection.connect(dsn, row_factory=dict_row) as conn:
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        result = {
            label: await (await conn.execute(sql, params)).fetchall()
            for (label, sql), params in zip(
                queries.items(),
                [(tenant,)] * 5 + [(tenant, root)] * 2 + [(tenant, batch)],
                strict=True,
            )
        }
    return result


async def approve(c, request_id, plan_hash):
    async with asyncio.timeout(12):
        while True:
            result = await decide(c, request_id, plan_hash, "procurement", "lead")
            if result.status_code != 409 or result.json().get("detail") != "approval_busy_retry":
                assert result.status_code == 200, f"Approval HTTP {result.status_code}"
                return
            await asyncio.sleep(0.4)


async def establish(http, worker, output):
    c = {"client": http}
    session, root = await _submit_unassigned_seats(c)
    path = f"/v1/approval-requests/{root}"
    original = await _get(c, path)
    await approve(c, root, original["plan_hash"])
    paid = (await wait_detail(http, worker, root, "blocked", output))["procurement_result"]
    assert paid["status"] == "purchased_unassigned"
    assert (paid["expected_seats"], paid["delivered_seats"], paid["pending_seats"]) == (3, 0, 3)
    [order] = paid["orders"]
    batches = []
    for index, person in enumerate(("emp", "lead", "peer"), 1):
        submission = await post(
            c, f"{REQUESTS}/{root}/revise", batch_body(order, [person]), who="hr"
        )
        assert submission.status_code == 200, f"Allocation HTTP {submission.status_code}"
        # Setup responses can carry legacy execution fields; never put them in evidence.
        batch = submission.json()["id"]
        await approve(c, batch, submission.json()["plan_hash"])
        batches.append(batch)
        row = await wait_detail(
            http, worker, batch, "blocked" if index == 3 else "succeeded", output
        )
        assert row["snapshot"]["procurement"]["total_cents"] == 0
    [step] = row["execution"]["steps"]
    assert step["operation"] == "money.bind_seat" and step["outcome_unknown"] is True
    assert step["attempts"] == 1 and step["code"] == "procurement_allocation_outcome_unknown"
    pending = (await _get(c, path))["procurement_result"]
    assert (pending["delivered_seats"], pending["pending_verification_seats"]) == (2, 1)
    [unverified] = pending["pending_verification"]
    assert (unverified["person_id"], unverified["batch_request_id"]) == ("peer", batches[-1])
    closed = public_json(
        await http.post(
            f"{REQUESTS}/{root}/manual-close",
            headers={**auth("security"), "Idempotency-Key": str(uuid4())},
            json={"reason": REASON},
        )
    )["manual_closure"]
    _assert_closure(closed, REASON, order, peer_name="peer")
    assert not closed["late_receipts"]
    return root, session, order, batches, closed


def check_artifacts(output, summary, expected):
    proof = json.loads((output / "network-and-result.json").read_text(encoding="utf-8"))
    assert proof["result"] == "passed" and proof["browser"]["channel"] == "msedge"
    assert set(proof) == {"result", "browser", "calls", "checks", "stage"}
    assert set(proof["browser"]) == {"channel", "version"}
    assert all(set(call) == {"view", "path", "method", "status"} for call in proof["calls"])
    assert all(proof["checks"][check] is True for check in expected)
    assert set(proof["checks"]) == expected
    assert all((output / name).stat().st_size > 0 for name in summary["screenshots"])
    assert set(summary | {"browser": proof["browser"]}) == SUMMARY_KEYS
    save(output / "summary.json", summary | {"browser": proof["browser"]})


async def test_late_receipt_edge_side_by_side_readback():
    tenant, config = settings()
    assert (ROOT / "apps/web/dist/index.html").is_file(), "build actual UI before running Edge"
    node = shutil.which("node")
    assert node, "Node and Playwright are required"
    output = ROOT / "tmp" / "t17-edge" / uuid4().hex[:12]
    work = output / "runtime"
    work.mkdir(parents=True)
    print(f"T17 Edge evidence: {output}", flush=True)
    api_port, supplier_port = port(), port()
    origin, supplier_origin = (f"http://{LOOPBACK}:{p}" for p in (api_port, supplier_port))
    held = {}
    try:
        async with (
            httpx.AsyncClient(trust_env=False) as upstream,
            httpx.AsyncClient(base_url=origin, trust_env=False, timeout=35) as http,
        ):
            proxy = late_proxy(upstream, supplier_port, held)
            listener = await asyncio.start_server(proxy.handle, LOOPBACK, 0)
            async with listener:
                proxy_origin = f"http://{LOOPBACK}:{listener.sockets[0].getsockname()[1]}"
                env = server_env(config, proxy_origin)
                with ExitStack() as processes:

                    def launch(label, args, environment=env):
                        return processes.enter_context(
                            running(args, cwd=work, env=environment, log=output / f"{label}.log")
                        )

                    supplier = launch(
                        "supplier",
                        [sys.executable, "-c", serve("apps.mockcorp.main", supplier_port)],
                    )
                    await healthy(upstream, supplier, supplier_origin, output)
                    api = launch("api", [sys.executable, "-c", serve("apps.api.main", api_port)])
                    await healthy(http, api, origin, output)
                    supplier_domain = await seed(tenant, config, http)
                    worker = launch(
                        "worker",
                        [
                            sys.executable,
                            "-c",
                            RUNNER + "import logging; from core.jobs import worker; "
                            "logging.basicConfig(level=logging.INFO); runner.run(worker.main())",
                        ],
                    )
                    root, session, order, batches, closed = await establish(http, worker, output)
                    third = batches[-1]
                    frozen = await snapshot(config, tenant, root, third)
                    [stock] = frozen["state"]
                    state = stock["state"]
                    assert state["balance_cents"] == 10000000 - 16500
                    assert (
                        set(state["orders"]) == {order} and state["orders"][order]["quantity"] == 3
                    )
                    assert len(state["seats"]) == 2 and len(proxy.calls) == 2
                    [run] = frozen["run"]
                    [entry] = run["journal"]["steps"]
                    assert entry["operation"] == "money.bind_seat"
                    # Only the isolated supplier fixture uses this correlation key.
                    supplier_key = entry["key"]
                    missing = all(row["key"] != supplier_key for row in frozen["receipts"])
                    assert missing, "third receipt existed at closure"
                    edge = launch(
                        "edge",
                        [node, str(ROOT / "scripts/t17_late_receipt_browser.mjs")],
                        {
                            **os_env(),
                            "TMP": str(work),
                            "TEMP": str(work),
                            "NO_PROXY": NO_PROXY,
                            "CASEFLOW_T17_BROWSER": json.dumps(
                                {
                                    "origin": origin,
                                    "output": str(output),
                                    "root": root,
                                    "session": session,
                                    "order": order,
                                    "batches": batches,
                                }
                            ),
                        },
                    )
                    await signal(output, edge, "closure-observed")
                    # The HTTP fence correctly rejects reusing the old call after closure.
                    # Model independent supplier delivery using the real atomic domain store.
                    result = await asyncio.to_thread(
                        supplier_domain.execute,
                        tenant,
                        "money.bind_seat",
                        held,
                        key=supplier_key,
                        actor="supplier:isolated-late-delivery",
                    )
                    assert result.status == 201, f"Late supplier commit status {result.status}"
                    seat = result.body["result"]["id"]
                    before = await snapshot(config, tenant, root, third)
                    [supplier_receipt] = [
                        row for row in before["receipts"] if row["key"] == supplier_key
                    ]
                    receipt_result = supplier_receipt["response"]["result"]
                    assert (supplier_receipt["status_code"], receipt_result["id"]) == (201, seat)
                    assert "delivered_at" not in receipt_result, (
                        "supplier did not attest delivery time"
                    )
                    assert supplier_receipt["created_at"] > datetime.fromisoformat(
                        closed["closed_at"]
                    )
                    assert len(before["state"][0]["state"]["seats"]) == 3
                    for field in ("ledger", "requests", "closure", "run", "late_count"):
                        unchanged = before[field] == frozen[field]
                        assert unchanged, f"late supplier delivery unexpectedly changed {field}"
                    save(output / "closure-observed-verified.json", {"seat": seat})
                    assert await asyncio.to_thread(edge.wait, timeout=90) == 0, (
                        f"Edge failed; inspect {output}"
                    )
                    after = await snapshot(config, tenant, root, third)
                    for field in before.keys() - {"late_count"}:
                        unchanged = after[field] == before[field]
                        assert unchanged, f"supplement or Edge refresh changed {field}"
                    assert before["late_count"] == [{"total": 0}] and after["late_count"] == [
                        {"total": 1}
                    ]
                    assert [call["status"] for call in proxy.calls] == [
                        201,
                        201,
                    ] and not proxy.errors
                    check_artifacts(
                        output,
                        {
                            "result": "passed",
                            "original": root,
                            "session": session,
                            "order": order,
                            "batches": batches,
                            "expected_seats": 3,
                            "delivered_at_closure": 2,
                            "unverified_at_closure": 1,
                            "currently_confirmed": 3,
                            "late_receipts_recorded": 1,
                            "supplier_delta": {
                                "balance_cents": 0,
                                "orders": 0,
                                "seats": 0,
                                "ledger": 0,
                            },
                            "screenshots": [
                                f"{view}-{size}.png"
                                for view in ("reopened-late-receipt", "assistant-closed")
                                for size in ("desktop", "mobile")
                            ],
                            "processes": {
                                "api": api.pid,
                                "supplier": supplier.pid,
                                "worker": worker.pid,
                                "node": edge.pid,
                            },
                        },
                        {
                            "baseline_closed",
                            "workspace_history",
                            "closure_snapshot",
                            "separate_timestamps",
                            "assistant_readonly",
                            "bodyless_browser_check",
                            "duplicate_no_double_count",
                            "readback_no_mutations",
                        },
                    )
    finally:
        for artifact in output.rglob("*"):
            if artifact.is_file() and artifact.suffix in {".json", ".log", ".png", ".new"}:
                clean = b"cf7:" not in artifact.read_bytes()
                assert clean, f"raw execution key found in {artifact.name}"
