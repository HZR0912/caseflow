"""Real Edge + independent worker on the local scripts.verify_integration database."""

import asyncio
import json
import shutil
import subprocess
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from tests.p7_browser_acceptance import ROOT, ProcurementApplication
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import detail, ledger, procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


def save(path, value):
    temporary = path.with_suffix(".new")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


async def signal(output, process, name):
    async with asyncio.timeout(90):
        while not (output / f"{name}.json").exists():
            assert process.poll() is None, f"Edge exited before {name}; inspect {output}"
            await asyncio.sleep(0.1)
    return json.loads((output / f"{name}.json").read_text(encoding="utf-8"))


async def snapshot(app, root, name):
    """Public detail and ledger; independently read the actual supplier state and receipt rows."""
    client = {"client": app.client}
    row = await detail(client, root, "hr")
    state = app.c["store"].snapshot(app.c["tenant"])
    async with app.c["service"].connection() as conn:
        rows = await (
            await conn.execute(
                "SELECT key,status_code,response FROM mockcorp_receipts "
                "WHERE tenant=%s ORDER BY key",
                (app.c["tenant"],),
            )
        ).fetchall()
        ids = await (
            await conn.execute(
                "SELECT id FROM approval_requests WHERE tenant=%s ORDER BY id", (app.c["tenant"],)
            )
        ).fetchall()
    value = {
        "original": {
            k: row.get(k)
            for k in ("id", "status", "plan_hash", "allocation_scope", "procurement_result")
        },
        "requests": [str(r["id"]) for r in ids],
        "receipts": {r["key"]: r for r in rows},
        "orders": state["orders"],
        "seats": state["seats"],
        "balance_cents": state["balance_cents"],
        "ledger": await ledger(client),
    }
    save(app.output / f"snapshot-{name}.json", value)
    return value


async def approve(app, request_id, plan_hash):
    body = {
        "operation_id": str(uuid4()),
        "plan_hash": plan_hash,
        "gate_id": "procurement",
        "decision": "approve",
        "reason": "已核对本次范围",
    }
    async with asyncio.timeout(10):
        while True:
            response = await app.client.post(
                f"/v1/approval-requests/{request_id}/decision", json=body, headers=auth("lead")
            )
            if (
                response.status_code == 409
                and response.json().get("detail") == "approval_busy_retry"
            ):
                await asyncio.sleep(0.15)
                continue
            assert response.is_success, response.text
            return


def new_receipt(before, after, operation):
    original, current = before["receipts"], after["receipts"]
    assert all(current[k] == v for k, v in original.items())
    [key] = current.keys() - original.keys()
    receipt = current[key]
    assert receipt["status_code"] == 201
    assert receipt["response"]["operation"] == operation
    assert receipt["response"]["dry_run"] is False
    return key, receipt["response"]["result"]


@pytest.mark.parametrize("race", [False, True], ids=["reopen-and-assign", "worker-after-review"])
async def test_original_paid_order_through_two_browser_batches(procurement, race):
    config = procurement["holder"][0]
    db = urlsplit(config.database_url)
    assert db.hostname in {"127.0.0.1", "localhost", "::1"} and db.path.startswith(
        "/caseflow_verify_"
    )
    assert urlsplit(config.redis_url).hostname in {"127.0.0.1", "localhost", "::1"}
    app = ProcurementApplication(procurement)
    app.env.update(
        ASSISTANT_MODEL_ENABLED="false",
        ASSISTANT_BUDGET_USD="0",
        ASSISTANT_BUDGET_UNLIMITED="false",
        PLANNING_PROVIDERS="[]",
        OTEL_EXPORTER_OTLP_TRACES_ENDPOINT="",
        LANGFUSE_PUBLIC_KEY="",
        LANGFUSE_SECRET_KEY="",
    )
    # Reuse the P7 API/supplier/MCP/worker processes and their isolated queue as-is.
    scenario = "worker-after-review" if race else "reopen-and-assign"
    output = app.output / f"{app.browser_count:02d}-p7-{scenario}-hr"
    output.mkdir()
    app.browser_count += 1
    print(f"T14 Edge evidence: {output}", flush=True)
    http = {"client": app.client}
    process = None
    try:
        await app.start()
        runtime = output / "browser-runtime"
        runtime.mkdir()
        with (output / "stdout.log").open("wb") as out, (output / "stderr.log").open("wb") as err:
            process = await asyncio.to_thread(
                subprocess.Popen,
                [shutil.which("node"), str(ROOT / "scripts/t14_paid_allocation_browser.mjs")],
                cwd=ROOT,
                stdout=out,
                stderr=err,
                env={
                    **app.env,
                    "TMP": str(runtime),
                    "TEMP": str(runtime),
                    "CASEFLOW_T14_BROWSER": json.dumps(
                        {"origin": app.url, "output": str(output), "race": race}
                    ),
                },
            )
        started = await signal(output, process, "original")
        root = started["root"]
        app.request_ids.append(root)
        path = f"/v1/assistant/conversations/{started['session']}/procurement-workspace"
        workspace = (await app.client.get(path, headers=auth("hr"))).json()
        assert workspace["request_ref"]["id"] == root
        assert workspace["draft"] is None
        frozen = (await detail(http, root, "hr"))["snapshot"]["procurement"]
        [quote] = frozen["quotes"]
        assert (quote["item_id"], quote["quantity"], quote["total_cents"]) == ("ci-seat", 3, 16500)
        assert frozen["assignments"] == {"ci-seat": []}
        unpaid = await snapshot(app, root, "unpaid")
        assert unpaid["requests"] == [root] and not unpaid["orders"] and not unpaid["seats"]
        await approve(app, root, unpaid["original"]["plan_hash"])
        await app.until(root, "blocked", actor="hr")
        paid = await snapshot(app, root, "paid")
        key, purchase = new_receipt(unpaid, paid, "money.create_order")
        order = purchase["id"]
        assert purchase["quantity"] == 3 and purchase["item"] == "ci-seat"
        assert (
            set(paid["orders"]) == {order}
            and paid["balance_cents"] == unpaid["balance_cents"] - 16500
        )
        [debit] = [e for e in paid["ledger"]["items"] if e["entry_type"] == "purchase"]
        assert debit["order_id"] == order and debit["amount_cents"] == -16500
        assert debit["idempotency_key"] == key
        assert paid["original"]["procurement_result"]["status"] == "purchased_unassigned"
        save(output / "original-verified.json", {})

        reviews = await signal(output, process, "reviews")
        assert reviews == {"root": root, "order": order}
        assert await snapshot(app, root, "reviewed") == paid
        save(output / "reviews-verified.json", {})
        before = paid
        deliveries = []
        for count, (name, person) in enumerate((("first", "emp"), ("second", "peer")), 1):
            batch = (await signal(output, process, name))["id"]
            app.request_ids.append(batch)
            queued = await snapshot(app, root, name + "-queued")
            for k in ("orders", "balance_cents", "ledger", "receipts", "seats"):
                assert queued[k] == before[k]
            assert set(queued["requests"]) - set(before["requests"]) == {batch}
            assert (
                queued["original"]["allocation_scope"]["reason"]
                == "procurement_allocation_batch_in_progress"
            )
            saved = await detail(http, batch, "hr")
            frozen = saved["snapshot"]["procurement"]
            assert frozen["total_cents"] == 0 and frozen["approval_total_cents"] == 16500
            assert not frozen["quotes"] and [g["gate_id"] for g in saved["gates"]] == [
                "procurement"
            ]
            [recipient] = frozen["assignments"]["ci-seat"]
            assert recipient["person_id"] == person
            await approve(app, batch, saved["plan_hash"])
            await app.until(batch, "succeeded", actor="hr")
            after = await snapshot(app, root, name + "-delivered")
            for k in ("orders", "balance_cents", "ledger"):
                assert after[k] == paid[k]
            key, seat = new_receipt(before, after, "money.bind_seat")
            assert seat["order_id"] == order and seat["user_id"] == recipient["identity_user_id"]
            assert set(after["seats"]) - set(before["seats"]) == {seat["id"]}
            deliveries.append({"seat_id": seat["id"], "person_id": person, "receipt_key": key})
            result = after["original"]["procurement_result"]
            assert result["deliveries"] == deliveries
            assert (
                result["delivered_seats"],
                result["expected_seats"],
                result["pending_seats"],
            ) == (count, 3, 3 - count)
            save(output / f"{name}-verified.json", {"deliveries": deliveries})
            if name == "first":
                checkpoint = "stale" if race else "second-review"
                reviewed = await signal(output, process, checkpoint)
                if race:
                    assert reviewed["reason"] == "procurement_assignee_already_licensed"
                assert await snapshot(app, root, checkpoint + "-before-confirm") == after
                save(output / f"{checkpoint}-verified.json", {})
            before = after
        assert await asyncio.to_thread(process.wait, timeout=45) == 0, output
        assert await snapshot(app, root, "reopened") == before
        report = json.loads((output / "network-and-result.json").read_text(encoding="utf-8"))
        assert all((output / file).is_file() for file in ("stdout.log", "stderr.log"))
        assert output == app.output / f"00-p7-{scenario}-hr"
        assert report["reopened_refusal"] == {
            "reason": "procurement_assignee_already_licensed",
            "commands": 0,
        }
        assert report["result"] == "passed" and report["original"] == root
        app.report(
            {
                "original": root,
                "order": order,
                "deliveries": deliveries,
                "pending": 1,
                "balance_cents": before["balance_cents"],
                "ledger_unchanged_since_purchase": True,
                "worker_pid": app.worker.pid,
                "api_pid": app.api.pid,
                "supplier_pid": app.supplier.pid,
            }
        )
    finally:
        if process and process.poll() is None:
            app.stop(process)
        await app.close()
