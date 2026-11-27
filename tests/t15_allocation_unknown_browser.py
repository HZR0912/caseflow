"""Real Edge acceptance for read-only verification of interrupted paid allocation."""

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
from datetime import timedelta
from urllib.parse import urlsplit

import h11
import httpx
import pytest

from tests.p7_browser_acceptance import ROOT, ProcurementApplication
from tests.t14_paid_allocation_browser import save, signal
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p5_onboarding_integration import business_today
from tests.test_p7_procurement_integration import detail, ledger, procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration

BIND = "/v1/money/seats"
RECEIPT = "/v1/execution-receipts"
HOP_HEADERS = {b"connection", b"keep-alive", b"transfer-encoding", b"content-length"}
FINANCIAL = ("orders", "balance_cents", "ledger")
SUPPLIER = (*FINANCIAL, "seats", "receipts", "oplog", "requests")


class SupplierProxy:
    """One HTTP exchange per connection. Never constructs a business response."""

    def __init__(self, client, upstream_port):
        self.client = client
        self.origin = f"http://127.0.0.1:{upstream_port}"
        self.interrupt = None
        self.calls = []
        self.errors = []

    async def handle(self, reader, writer):
        protocol = h11.Connection(h11.SERVER)
        request = None
        body = bytearray()
        try:
            async with asyncio.timeout(30):
                while True:
                    event = protocol.next_event()
                    if event is h11.NEED_DATA:
                        protocol.receive_data(await reader.read(65536))
                    elif isinstance(event, h11.Request):
                        request = event
                    elif isinstance(event, h11.Data):
                        body.extend(event.data)
                    elif isinstance(event, h11.EndOfMessage):
                        await self.forward(protocol, writer, request, bytes(body))
                        break
                    elif isinstance(event, h11.ConnectionClosed):
                        break
        except (h11.ProtocolError, httpx.HTTPError, TimeoutError, OSError) as exc:
            self.errors.append(type(exc).__name__)
        finally:
            writer.close()
            await writer.wait_closed()

    async def forward(self, protocol, writer, request, body):
        target = request.target.decode("ascii")
        assert target.startswith("/") and not target.startswith("//")
        method = request.method.decode("ascii")
        headers = [(k, v) for k, v in request.headers if k not in HOP_HEADERS | {b"host"}]
        record = None
        if method == "POST" and target in {BIND, RECEIPT}:
            key = (
                dict(headers)[b"idempotency-key"].decode("ascii")
                if target == BIND
                else json.loads(body)["key"]
            )
            record = {"method": method, "path": target, "key": key, "forwarded": False}
            self.calls.append(record)
        fault = self.interrupt if target == BIND and method == "POST" else None
        if fault:
            self.interrupt = None
            record["fault"] = fault
            if fault == "before_commit":
                return
        async with self.client.stream(
            method, self.origin + target, headers=headers, content=body
        ) as upstream:
            payload = b"".join([chunk async for chunk in upstream.aiter_raw()])
            if record is not None:
                record.update(forwarded=True, status=upstream.status_code)
                if target == RECEIPT:
                    record["receipt_status"] = json.loads(payload).get("status")
            if fault == "after_commit":
                # Upstream has answered and persisted its receipt; send no response bytes.
                return
            output_headers = [
                (k, v) for k, v in upstream.headers.raw if k.lower() not in HOP_HEADERS
            ]
            output_headers.extend(
                [(b"connection", b"close"), (b"content-length", str(len(payload)).encode())]
            )
            writer.write(
                protocol.send(
                    h11.Response(status_code=upstream.status_code, headers=output_headers)
                )
            )
            if payload:
                writer.write(protocol.send(h11.Data(data=payload)))
            writer.write(protocol.send(h11.EndOfMessage()))
            await writer.drain()


def fields(row, *names):
    return {name: row[name] for name in names if name in row}


def redact_keys(value):
    if isinstance(value, str) and value.startswith("cf7:"):
        return "rcpt-" + hashlib.sha256(value.encode()).hexdigest()[:12]
    if isinstance(value, dict):
        return {redact_keys(key): redact_keys(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_keys(item) for item in value]
    return value


def redacted_snapshot(result):
    return redact_keys(snapshot_fields(result))


def snapshot_fields(result):
    original = result["original"]
    root = fields(original, "id", "status", "plan_hash")
    scope = original.get("allocation_scope") or {}
    root["allocation_scope"] = fields(scope, "available", "order_id", "item_id")
    if isinstance(scope.get("reason"), str) and scope["reason"].startswith("procurement_"):
        root["allocation_scope"]["reason_code"] = scope["reason"]
    delivery = original["procurement_result"]
    root["procurement_result"] = {
        **fields(
            delivery,
            "status",
            "orders",
            "expected_seats",
            "delivered_seats",
            "pending_seats",
            "pending_verification_seats",
            "seat_ids",
        ),
        "deliveries": [
            fields(row, "person_id", "seat_id", "receipt_key", "order_id", "item_id")
            for row in delivery.get("deliveries", [])
        ],
        "pending_verification": [
            fields(row, "person_id", "batch_request_id", "step_id", "item_id", "order_id")
            for row in delivery.get("pending_verification", [])
        ],
    }
    return {
        "original": root,
        "batches": {
            key: fields(row, "id", "status", "waiting_reason")
            for key, row in result["batches"].items()
        },
        "orders": {
            key: fields(row, "id", "item", "quantity", "total_cents", "refunded_cents")
            for key, row in result["orders"].items()
        },
        "seats": {
            key: fields(row, "id", "order_id", "item", "user_id", "active")
            for key, row in result["seats"].items()
        },
        "balance_cents": result["balance_cents"],
        "ledger": {
            **fields(result["ledger"], "balance_cents"),
            "items": [ledger_entry(row) for row in result["ledger"]["items"]],
        },
        "receipts": {
            key: {
                **fields(row, "key", "status_code"),
                "operation": row["response"].get("operation"),
                "result_id": (row["response"].get("result") or {}).get("id"),
            }
            for key, row in result["receipts"].items()
        },
        "oplog": [
            fields(
                row,
                "id",
                "operation",
                "dry_run",
                "replayed",
                "status_code",
                "outcome",
                "result_id",
                "idempotency_key",
            )
            for row in result["oplog"]
        ],
        "requests": result["requests"],
    }


def ledger_entry(row):
    return fields(row, "entry_type", "order_id", "amount_cents", "idempotency_key")


def assert_redacted(value):
    if isinstance(value, dict):
        assert not value.keys() & {
            "snapshot",
            "purpose",
            "reason",
            "credential",
            "response",
            "display_name",
            "execution_payload",
            "auth_credentials",
        }
        for item in value.values():
            assert_redacted(item)
    elif isinstance(value, list):
        for item in value:
            assert_redacted(item)


async def snapshot(app, output, root, phase, batch_ids=()):
    http = {"client": app.client}
    original = await detail(http, root, "hr")
    batches = {batch: await detail(http, batch, "hr") for batch in batch_ids}
    account_ledger = await ledger(http)
    tenant = app.c["tenant"]
    async with app.c["service"].connection() as conn, conn.transaction():
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        state = (
            await (
                await conn.execute("SELECT state FROM mockcorp_state WHERE tenant=%s", (tenant,))
            ).fetchone()
        )["state"]
        receipts = await (
            await conn.execute(
                "SELECT key,status_code,response FROM mockcorp_receipts "
                "WHERE tenant=%s ORDER BY key",
                (tenant,),
            )
        ).fetchall()
        oplog = await (
            await conn.execute(
                "SELECT id,operation,dry_run,replayed,status_code,outcome,"
                "result_id,idempotency_key "
                "FROM mockcorp_oplog WHERE tenant=%s ORDER BY id",
                (tenant,),
            )
        ).fetchall()
        requests = await (
            await conn.execute(
                "SELECT id FROM approval_requests WHERE tenant=%s ORDER BY id", (tenant,)
            )
        ).fetchall()
    result = {
        "original": original,
        "batches": batches,
        "orders": state["orders"],
        "seats": state["seats"],
        "balance_cents": state["balance_cents"],
        "ledger": account_ledger,
        "receipts": {r["key"]: r for r in receipts},
        "oplog": oplog,
        "requests": [str(row["id"]) for row in requests],
    }
    path = output / f"snapshot-{phase}.json"
    save(path, redacted_snapshot(result))
    assert_redacted(json.loads(path.read_text(encoding="utf-8")))
    return result


def new_receipt(before, after, operation):
    original, current = before["receipts"], after["receipts"]
    preserved = all(k in current and current[k] == v for k, v in original.items())
    assert preserved, "Original receipt changed"
    added = current.keys() - original.keys()
    assert len(added) == 1
    key = next(iter(added))
    receipt = current[key]
    valid = (
        receipt["status_code"] == 201
        and receipt["response"]["operation"] == operation
        and receipt["response"]["dry_run"] is False
    )
    assert valid, "New receipt does not match expected operation"
    return key, receipt["response"]["result"]


def bind_writes(value):
    return [r for r in value["oplog"] if r["operation"] == "money.bind_seat" and not r["dry_run"]]


def unchanged(before, after, fields):
    for field in fields:
        matches = before[field] == after[field]
        assert matches, f"unexpected change: {field}"


def counts(value, delivered, pending, verifying):
    result = value["original"]["procurement_result"]
    assert (result["delivered_seats"], result["expected_seats"], result["pending_seats"]) == (
        delivered,
        3,
        pending,
    )
    assert len(result.get("pending_verification", [])) == verifying
    assert result.get("pending_verification_seats", 0) == verifying
    return result


def one_new_bind(before, after, order, recipient, *, person="peer"):
    key, seat = new_receipt(before, after, "money.bind_seat")
    assert seat["order_id"] == order and seat["item"] == "ci-seat"
    assert seat["user_id"] == recipient and seat["active"] is True
    matches = after["seats"] == {**before["seats"], seat["id"]: seat}
    assert matches, "Evidence comparison failed"
    old_writes, writes = bind_writes(before), bind_writes(after)
    matches = writes[:-1] == old_writes
    assert matches, "Evidence comparison failed"
    [write] = writes[len(old_writes) :]
    matches = (
        write["idempotency_key"],
        write["status_code"],
        write["replayed"],
        write["result_id"],
    ) == (key, 201, False, seat["id"])
    assert matches, "Evidence comparison failed"
    unchanged(before, after, FINANCIAL)
    return {"person_id": person, "receipt_key": key, "seat_id": seat["id"]}


async def seed_personnel(app):
    today = business_today()
    person = await app.client.put(
        "/v1/onboarding/personnel",
        headers=auth("hr"),
        json={
            "person_id": "peer",
            "display_name": "小陈",
            "username": "proc_peer",
            "job_role": "engineer",
            "employment_start": (today - timedelta(days=1)).isoformat(),
            "employment_end": (today + timedelta(days=60)).isoformat(),
            "expected_version": 0,
        },
    )
    assert person.status_code == 200


async def establish_stock(app, output, process):
    original = await signal(output, process, "original")
    root, session = original["root"], original["session"]
    app.request_ids.append(root)
    workspace = await app.client.get(
        f"/v1/assistant/conversations/{session}/procurement-workspace", headers=auth("hr")
    )
    assert workspace.is_success
    matches = workspace.json()["request_ref"]["id"] == root and workspace.json()["draft"] is None
    assert matches, "Evidence comparison failed"
    unpaid = await snapshot(app, output, root, "unpaid")
    row = unpaid["original"]
    assert row["status"] == "awaiting_approval"
    frozen = row["snapshot"]["procurement"]
    [quote] = frozen["quotes"]
    assert (quote["item_id"], quote["quantity"], quote["total_cents"]) == ("ci-seat", 3, 16500)
    assert frozen["assignments"] == {"ci-seat": []}
    assert unpaid["requests"] == [root] and not unpaid["orders"] and not unpaid["seats"]
    save(output / "original-verified.json", {})

    await signal(output, process, "original-approved")
    await app.until(root, "blocked", actor="hr")
    paid = await snapshot(app, output, root, "paid")
    key, purchase = new_receipt(unpaid, paid, "money.create_order")
    order = purchase["id"]
    assert (purchase["item"], purchase["quantity"]) == ("ci-seat", 3)
    matches = set(paid["orders"]) == {order} and not paid["seats"] and not bind_writes(paid)
    assert matches, "Evidence comparison failed"
    assert paid["balance_cents"] == unpaid["balance_cents"] - 16500
    [debit] = [e for e in paid["ledger"]["items"] if e["entry_type"] == "purchase"]
    matches = (debit["order_id"], debit["amount_cents"], debit["idempotency_key"]) == (
        order,
        -16500,
        key,
    )
    assert matches, "Evidence comparison failed"
    assert counts(paid, 0, 3, 0)["status"] == "purchased_unassigned"
    save(output / "original-approved-verified.json", {"order": order})

    first = (await signal(output, process, "first-submitted"))["id"]
    app.request_ids.append(first)
    queued = await snapshot(app, output, root, "first-submitted", [first])
    unchanged(paid, queued, (*FINANCIAL, "seats", "receipts", "oplog"))
    assert set(queued["requests"]) - set(paid["requests"]) == {first}
    recipient = check_intent(queued["batches"][first], order, person="emp")
    save(output / "first-submitted-verified.json", {})
    await signal(output, process, "first-approved")
    await app.until(first, "succeeded", actor="hr")
    baseline = await snapshot(app, output, root, "first-delivered", [first])
    delivery = one_new_bind(paid, baseline, order, recipient, person="emp")
    matches = counts(baseline, 1, 2, 0)["deliveries"] == [delivery]
    assert matches, "Evidence comparison failed"
    save(output / "first-approved-verified.json", {})
    return root, order, baseline


async def launch(app, output, config):
    runtime = output / "browser-runtime"
    runtime.mkdir()
    node = shutil.which("node")
    assert node, "Node is required to launch Edge"
    runtime_keys = (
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
    browser_env = {
        **{key: os.environ[key] for key in runtime_keys if key in os.environ},
        "TMP": str(runtime),
        "TEMP": str(runtime),
        "NO_PROXY": "127.0.0.1,localhost,::1",
        "CASEFLOW_T15_BROWSER": json.dumps({**config, "origin": app.url, "output": str(output)}),
    }
    with (output / "stdout.log").open("wb") as out, (output / "stderr.log").open("wb") as err:
        return await asyncio.to_thread(
            subprocess.Popen,
            [node, str(ROOT / "scripts/t15_allocation_unknown_browser.mjs")],
            cwd=ROOT,
            stdout=out,
            stderr=err,
            env=browser_env,
        )


def check_intent(batch, order, *, person="peer"):
    frozen = batch["snapshot"]["procurement"]
    assert frozen["allocation_order_id"] == order
    assert frozen["total_cents"] == 0 and frozen["approval_total_cents"] == 16500
    [recipient] = frozen["assignments"]["ci-seat"]
    assert recipient["person_id"] == person
    return recipient["identity_user_id"]


async def assert_parked_not_due(app, batch):
    # A parked allocation must not consume dispatch slots on periodic polling.
    for _ in range(3):
        assert app.worker.poll() is None
        assert batch not in await app.c["jobs"].due()
        await asyncio.sleep(2)


async def exercise(app, proxy, output, process, root, order, committed, baseline):
    batch = (await signal(output, process, "submitted"))["id"]
    app.request_ids.append(batch)
    recipient = check_intent(await detail({"client": app.client}, batch, "hr"), order)
    calls_before_fault = len(proxy.calls)
    proxy.interrupt = "after_commit" if committed else "before_commit"
    save(output / "submitted-verified.json", {})

    await signal(output, process, "approved")
    stopped = await app.until(batch, "blocked", actor="hr")
    [step] = stopped["execution"]["steps"]
    assert (step["operation"], step["outcome_unknown"], step["attempts"], step["code"]) == (
        "money.bind_seat",
        True,
        1,
        "procurement_allocation_outcome_unknown",
    )
    [interrupted] = proxy.calls[calls_before_fault:]
    assert interrupted["path"] == BIND and interrupted["forwarded"] == committed
    assert interrupted.get("status") == (201 if committed else None)
    before = await snapshot(app, output, root, "before-check", [batch])
    pending = counts(before, 1, 1, 1)
    matches = pending["deliveries"] == baseline["original"]["procurement_result"]["deliveries"]
    assert matches, "Evidence comparison failed"
    assert pending["pending_verification"] == [
        {
            "person_id": "peer",
            "display_name": "小陈",
            "batch_request_id": batch,
            "step_id": step["step_id"],
            "item_id": "ci-seat",
            "order_id": order,
        }
    ]
    assert before["original"]["allocation_scope"]["available"] is False
    assert set(before["requests"]) - set(baseline["requests"]) == {batch}
    unchanged(baseline, before, FINANCIAL)
    if committed:
        delivery = one_new_bind(baseline, before, order, recipient)
        matches = delivery["receipt_key"] == interrupted["key"]
        assert matches, "Evidence comparison failed"
    else:
        unchanged(baseline, before, ("seats", "receipts", "oplog"))
    save(output / "approved-verified.json", {})

    await signal(output, process, "pending-reopened")
    await assert_parked_not_due(app, batch)
    reopened = await snapshot(app, output, root, "pending-reopened", [batch])
    unchanged(before, reopened, SUPPLIER)
    matches = counts(reopened, 1, 1, 1) == pending
    assert matches, "Evidence comparison failed"
    matches = proxy.calls[calls_before_fault:] == [interrupted]
    assert matches, "Evidence comparison failed"
    save(output / "pending-reopened-verified.json", {"parked_not_due": True})

    checked = await signal(output, process, "checked")
    expected = "verified_delivered" if committed else "verified_not_committed"
    matches = checked == {
        "outcome": expected,
        "batch_request_id": batch,
        "checked_steps": [step["step_id"]],
    }
    assert matches, "Evidence comparison failed"
    after = await snapshot(app, output, root, "after-check", [batch])
    unchanged(before, after, SUPPLIER)
    assert after["original"]["allocation_scope"] == {
        "available": True,
        "order_id": order,
        "item_id": "ci-seat",
    }
    receipt_reads = proxy.calls[calls_before_fault + 1 :]
    matches = receipt_reads == [
        {
            "method": "POST",
            "path": RECEIPT,
            "key": interrupted["key"],
            "forwarded": True,
            "status": 200,
            "receipt_status": "committed" if committed else "missing",
        }
    ] * (1 if committed else 2)
    assert matches, "Evidence comparison failed"
    settled = after["batches"][batch]
    matches = settled["execution"] == before["batches"][batch]["execution"]
    assert matches, "Evidence comparison failed"
    assert step["outcome_unknown"] and step["attempts"] == 1
    assert settled["procurement_result"]["unknown_steps"] == []
    assert settled["business"]["payments"]["has_unknown"] is False
    starting = pending["deliveries"]
    matches = counts(after, 2 if committed else 1, 1 if committed else 2, 0)["deliveries"] == (
        [*starting, delivery] if committed else starting
    )
    assert matches, "Evidence comparison failed"
    after_check_writes = len(bind_writes(after))
    save(output / "checked-verified.json", {})

    if not committed:
        retry = (await signal(output, process, "resubmitted"))["id"]
        assert retry != batch
        app.request_ids.append(retry)
        assert check_intent(await detail({"client": app.client}, retry, "hr"), order) == recipient
        queued = await snapshot(app, output, root, "resubmitted", [batch, retry])
        unchanged(after, queued, (*FINANCIAL, "seats", "receipts", "oplog"))
        assert set(queued["requests"]) - set(after["requests"]) == {retry}
        save(output / "resubmitted-verified.json", {})
        await signal(output, process, "reapproved")
        await app.until(retry, "succeeded", actor="hr")
        delivered = await snapshot(app, output, root, "retry-delivered", [batch, retry])
        delivery = one_new_bind(after, delivered, order, recipient)
        matches = delivery["receipt_key"] != interrupted["key"]
        assert matches, "Evidence comparison failed"
        matches = delivery["receipt_key"] == proxy.calls[-1]["key"]
        assert matches, "Evidence comparison failed"
        matches = proxy.calls[calls_before_fault + 3 :] == [
            {
                "method": "POST",
                "path": BIND,
                "key": delivery["receipt_key"],
                "forwarded": True,
                "status": 201,
            }
        ]
        assert matches, "Evidence comparison failed"
        save(output / "reapproved-verified.json", {})
        after = delivered

    assert await asyncio.to_thread(process.wait, timeout=60) == 0, output
    final = await snapshot(app, output, root, "final-reopened", app.request_ids[1:])
    unchanged(after, final, SUPPLIER)
    matches = counts(final, 2, 1, 0)["deliveries"] == [*starting, delivery]
    assert matches, "Evidence comparison failed"
    matches = not proxy.errors
    assert matches, "Evidence comparison failed"
    report = json.loads((output / "network-and-result.json").read_text(encoding="utf-8"))
    assert report["result"] == "passed" and report["checks"]["verification"]["outcome"] == expected
    assert (report["original"], report["order"], report["first"], report["batch"]) == (
        root,
        order,
        app.request_ids[1],
        batch,
    )
    assert len(report["checks"]["commands"]) == (13 if committed else 16)
    for frame in (
        "assistant-workbench",
        "paid",
        "before-check",
        "after-check",
        *(() if committed else ("final",)),
    ):
        for size in ("desktop", "mobile"):
            assert (output / f"{frame}-{size}.png").stat().st_size > 0
    report = {
        "result": "passed",
        "outcome": expected,
        "original": root,
        "order": order,
        "requests": app.request_ids,
        "balance_cents": final["balance_cents"],
        "debits": [
            ledger_entry(e) for e in final["ledger"]["items"] if e["entry_type"] == "purchase"
        ],
        "bind_writes": {
            "seeded": len(bind_writes(baseline)),
            "before_check": len(bind_writes(before)),
            "after_check": after_check_writes,
            "final": len(bind_writes(final)),
        },
        "supplier_unchanged_during_check": True,
        "deliveries": [
            fields(row, "person_id", "seat_id", "receipt_key", "order_id", "item_id")
            for row in [*starting, delivery]
        ],
        "worker_pid": app.worker.pid,
        "api_pid": app.api.pid,
        "supplier_pid": app.supplier.pid,
    }
    report = redact_keys(report)
    save(output / "summary.json", report)
    for path in [
        *output.glob("snapshot-*.json"),
        output / "summary.json",
        output / "network-and-result.json",
    ]:
        text = path.read_text(encoding="utf-8")
        matches = "cf7:" not in text
        assert matches, "Evidence comparison failed"
        assert_redacted(json.loads(text))
    app.report(report)


class T15BrowserApplication(ProcurementApplication):
    async def start_supplier(self):
        self.supplier = self.spawn(
            "supplier",
            "import uvicorn; uvicorn.run('apps.mockcorp.main:app',"
            f"host='127.0.0.1',port={self.supplier_port},log_level='info')",
        )
        for _ in range(100):
            matches = self.supplier.poll() is None
            assert matches, self.output
            try:
                response = await self.client.get(self.env["MOCKCORP_URL"] + "/healthz")
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.1)
        raise AssertionError("supplier did not start: " + str(self.output))


@pytest.mark.parametrize(
    "committed", [True, False], ids=["verified_succeeded", "verified_not_committed"]
)
async def test_read_only_allocation_verification_in_edge(procurement, committed):
    config = procurement["holder"][0]
    db = urlsplit(config.database_url)
    local_db = db.hostname in {"127.0.0.1", "localhost", "::1"} and db.path.startswith(
        "/caseflow_verify_"
    )
    assert local_db, "Isolated verification database URL must target local test instance"
    local_redis = urlsplit(config.redis_url).hostname in {"127.0.0.1", "localhost", "::1"}
    assert local_redis, "Isolated verification Redis URL must target local test instance"
    app = T15BrowserApplication(procurement)
    app.env.update(
        # Keep the worker's local quote requests off the system proxy.
        NO_PROXY="127.0.0.1,localhost,::1",
        MOCKCORP_TRANSPORT="http",
        MOCKCORP_PROVIDER_GRANT_SECRET=app.env["PROVIDER_GRANT_SECRET"],
        PLANNING_PROVIDERS="[]",
        ASSISTANT_MODEL_ENABLED="false",
        ASSISTANT_BUDGET_USD="0",
        ASSISTANT_BUDGET_UNLIMITED="false",
        OTEL_EXPORTER_OTLP_TRACES_ENDPOINT="",
        LANGFUSE_PUBLIC_KEY="",
        LANGFUSE_SECRET_KEY="",
    )
    app.env.pop("T14_SOURCE", None)
    scenario = "verified_succeeded" if committed else "verified_not_committed"
    output = app.output / f"{app.browser_count:02d}-t15-{scenario}"
    output.mkdir()
    app.browser_count += 1
    print(f"T15 Edge evidence: {output}", flush=True)
    process = None
    async with httpx.AsyncClient(trust_env=False) as upstream:
        proxy = SupplierProxy(upstream, app.supplier_port)
        server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
        async with server:
            try:
                await app.start_supplier()
                app.env["MOCKCORP_URL"] = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
                await app.start_api()
                app.start_worker()
                await seed_personnel(app)
                process = await launch(app, output, {"committed": committed})
                root, order, baseline = await establish_stock(app, output, process)
                await exercise(app, proxy, output, process, root, order, committed, baseline)
            finally:
                if process and process.poll() is None:
                    app.stop(process)
                try:
                    await app.close()
                finally:
                    save(
                        app.output / "supplier-proxy.json",
                        redact_keys({"calls": proxy.calls, "errors": proxy.errors}),
                    )
                    matches = "cf7:" not in (app.output / "supplier-proxy.json").read_text(
                        encoding="utf-8"
                    )
                    assert matches, "Evidence comparison failed"
