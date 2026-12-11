"""Actual MCP process crashes, current approval loss and financial read consistency."""

import asyncio
import json
import os
import subprocess
import sys
from uuid import uuid4

import pytest
import pytest_asyncio

from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401
from tests.test_p7_completion_integration import post, purchased_unassigned
from tests.test_p7_procurement_integration import decide, detail, drive, ledger, submit
from tests.test_p7_procurement_integration import procurement as procurement

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def supplier_process(procurement):
    from tests.p7_browser_acceptance import ProcurementApplication

    live = ProcurementApplication(procurement)
    try:
        await live.start_supplier()
        yield live
    finally:
        await live.close()


@pytest.mark.private_job_queue
@pytest.mark.parametrize("stop", ["none", "cancel", "revoked", "expired"])
async def test_worker_process_crash_after_order_commit_reconciles_original_key(
    procurement, supplier_process, tmp_path, stop
):
    c = procurement
    row = (await submit(c, [("ci-seat", 1)], expected=5500)).json()
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).status_code == 200
    settings = c["holder"][0]
    config = settings.model_dump(mode="json", exclude={"planning_providers"})
    config["mockcorp_url"] = supplier_process.env["MOCKCORP_URL"]
    config["mockcorp_transport"] = "mcp_stdio"
    for name in ("execution_encryption_key", "provider_grant_secret", "provider_service_identity"):
        config[name] = getattr(settings, name).get_secret_value()
    env = {
        **os.environ,
        "CASEFLOW_MCP_SETTINGS": json.dumps(config),
        "CASEFLOW_MCP_REQUEST_ID": row["id"],
        "CASEFLOW_MCP_PAUSE_OPERATION": "money.create_order",
    }
    marker = tmp_path / "order-committed.txt"
    process = await asyncio.to_thread(
        subprocess.Popen,
        [sys.executable, "-m", "tests.mcp_worker_process", "crash", str(marker)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        for _ in range(1200):
            if marker.exists():
                break
            if process.poll() is not None:
                _, err = await asyncio.to_thread(process.communicate, timeout=5)
                current = await detail(c, row["id"])
                pytest.fail(
                    "worker before commit: "
                    + err.decode(errors="replace")[-1500:]
                    + " persisted="
                    + str((current["status"], current.get("waiting_reason")))
                )
            await asyncio.sleep(0.05)
        else:
            pytest.fail("real worker did not reach supplier commit")
    finally:
        if process.poll() is None:
            process.kill()
        await asyncio.to_thread(process.communicate, timeout=10)
    state = c["store"].snapshot(c["tenant"])
    assert len(state["orders"]) == 1 and not state["seats"]
    assert state["balance_cents"] == 9994500
    if stop == "cancel":
        stopped = await c["client"].post(
            f"/v1/approval-requests/{row['id']}/cancel", headers=auth("emp"), json={}
        )
        assert stopped.status_code == 200, stopped.text
    elif stop == "revoked":
        config["auth_credentials"] = [
            dict(i, active=False) if i["user_id"] == "lead" else i
            for i in config["auth_credentials"]
        ]
        env["CASEFLOW_MCP_SETTINGS"] = json.dumps(config)
        c["holder"][0] = settings.model_copy(
            update={
                "auth_credentials": [
                    i.model_copy(update={"active": False}) if i.user_id == "lead" else i
                    for i in settings.auth_credentials
                ]
            }
        )
    elif stop == "expired":
        async with c["service"].connection() as conn:
            # Temporal fault only; never fabricate a successful business effect.
            await conn.execute(
                "UPDATE approval_requests SET expires_at=now()-interval '1 second' WHERE id=%s",
                (row["id"],),
            )
    restarted = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "tests.mcp_worker_process", "drain", str(marker)],
        env=env,
        capture_output=True,
        timeout=90,
    )
    assert restarted.returncode == 0, restarted.stderr.decode(errors="replace")[-1500:]
    current = await detail(c, row["id"])
    state = c["store"].snapshot(c["tenant"])
    assert len(state["orders"]) == 1 and state["balance_cents"] == 9994500
    assert len(state["seats"]) == (1 if stop == "none" else 0), (
        current["status"],
        current.get("waiting_reason"),
        current["execution"],
    )
    assert (
        current["status"] == "succeeded"
        if stop == "none"
        else current["status"] in {"cancelled", "expired", "blocked"}
    )
    steps = current["execution"]["steps"]
    order = next(e for e in steps if e["operation"] == "money.create_order")
    assert order["status"] == "succeeded" and not order.get("outcome_unknown")
    page = await ledger(c)
    assert len([e for e in page["items"] if e["entry_type"] == "purchase"]) == 1
    assert page["journal_total_cents"] == state["balance_cents"]


@pytest.mark.private_job_queue
async def test_worker_process_crash_after_refund_commit_reconciles_original_key(
    procurement, supplier_process, tmp_path
):
    c = procurement
    parent, order_id = await purchased_unassigned(c)
    business_key = str(uuid4())
    body = {"order_id": order_id, "amount_cents": 11000, "reason": "退款提交后进程退出"}
    path = f"/v1/procurement/requests/{parent['id']}/refunds"
    created = await post(c, path, body, key=business_key)
    assert created.status_code == 200, created.text
    refund = created.json()
    assert (
        await decide(c, refund["id"], refund["plan_hash"], "procurement", "lead")
    ).status_code == 200
    assert await drive(c, refund["id"]) == "awaiting_approval"
    assert not c["store"].snapshot(c["tenant"])["refunds"]
    assert (
        await decide(c, refund["id"], refund["plan_hash"], "finance", "finance")
    ).status_code == 200

    settings = c["holder"][0]
    config = settings.model_dump(mode="json", exclude={"planning_providers"})
    config["mockcorp_url"] = supplier_process.env["MOCKCORP_URL"]
    config["mockcorp_transport"] = "mcp_stdio"
    for name in ("execution_encryption_key", "provider_grant_secret", "provider_service_identity"):
        config[name] = getattr(settings, name).get_secret_value()
    env = {
        **os.environ,
        "CASEFLOW_MCP_SETTINGS": json.dumps(config),
        "CASEFLOW_MCP_REQUEST_ID": refund["id"],
        "CASEFLOW_MCP_PAUSE_OPERATION": "money.refund",
    }
    marker = tmp_path / "refund-committed.txt"
    process = await asyncio.to_thread(
        subprocess.Popen,
        [sys.executable, "-m", "tests.mcp_worker_process", "crash", str(marker)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        for _ in range(1200):
            if marker.exists():
                break
            if process.poll() is not None:
                _, error = await asyncio.to_thread(process.communicate, timeout=5)
                pytest.fail(
                    "refund worker exited before supplier commit: "
                    + error.decode(errors="replace")[-1500:]
                )
            await asyncio.sleep(0.05)
        else:
            pytest.fail("refund worker did not reach supplier commit")
    finally:
        if process.poll() is None:
            process.kill()
        await asyncio.to_thread(process.communicate, timeout=10)

    state = c["store"].snapshot(c["tenant"])
    assert len(state["orders"]) == len(state["refunds"]) == 1
    assert state["orders"][order_id]["refunded_cents"] == 11000
    assert state["balance_cents"] == 10000000
    replay = await post(c, path, body, key=business_key)
    assert replay.status_code == 200 and replay.json()["id"] == refund["id"]

    env.pop("CASEFLOW_MCP_PAUSE_OPERATION")
    restarted = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "tests.mcp_worker_process", "drain", str(marker)],
        env=env,
        capture_output=True,
        timeout=90,
    )
    assert restarted.returncode == 0, restarted.stderr.decode(errors="replace")[-1500:]
    current = await detail(c, refund["id"])
    assert current["status"] == "succeeded"
    proof = current["snapshot"]["procurement"]["refund"]
    assert proof["payment_receipt_key"]
    refund_step = next(
        step for step in current["execution"]["steps"] if step["operation"] == "money.refund"
    )
    assert refund_step["status"] == "succeeded" and not refund_step.get("outcome_unknown")
    async with c["service"].connection() as conn:
        payment_receipt = await (
            await conn.execute(
                "SELECT response FROM mockcorp_receipts WHERE tenant=%s AND key=%s",
                (c["tenant"], proof["payment_receipt_key"]),
            )
        ).fetchone()
        refund_receipt = await (
            await conn.execute(
                "SELECT response FROM mockcorp_receipts WHERE tenant=%s AND key=%s",
                (c["tenant"], refund_step["key"]),
            )
        ).fetchone()
        operations_row = await (
            await conn.execute(
                "SELECT kind,parent_request_id,result_request_id FROM procurement_operations "
                "WHERE tenant=%s AND business_key=%s",
                (c["tenant"], business_key),
            )
        ).fetchone()
    assert payment_receipt["response"]["result"]["id"] == order_id
    assert refund_receipt["response"]["result"]["order_id"] == order_id
    assert refund_receipt["response"]["result"]["amount_cents"] == 11000
    assert operations_row == {
        "kind": "refund",
        "parent_request_id": parent["id"],
        "result_request_id": refund["id"],
    }
    page = await ledger(c)
    assert len([entry for entry in page["items"] if entry["entry_type"] == "refund"]) == 1
    assert page["journal_total_cents"] == 10000000
    final_replay = await post(c, path, body, key=business_key)
    assert final_replay.status_code == 200 and final_replay.json()["id"] == refund["id"]
    assert len(c["store"].snapshot(c["tenant"])["refunds"]) == 1


@pytest.mark.parametrize("loss", ["rejected", "expired", "revoked_lead", "missing"])
async def test_high_amount_never_pays_without_all_current_required_approvals(procurement, loss):
    c = procurement
    row = (await submit(c, [("design-seat", 2)], expected=519800)).json()
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).status_code == 200
    assert await drive(c, row["id"]) == "awaiting_approval"
    if loss == "rejected":
        result = await c["client"].post(
            f"/v1/approval-requests/{row['id']}/decision",
            headers=auth("finance"),
            json={
                "decision": "reject",
                "reason": "预算不批准",
                "plan_hash": row["plan_hash"],
                "gate_id": "finance",
                "operation_id": str(uuid4()),
            },
        )
        assert result.status_code == 200, result.text
    elif loss != "missing":
        assert (
            await decide(c, row["id"], row["plan_hash"], "finance", "finance")
        ).status_code == 200
        if loss == "expired":
            async with c["service"].connection() as conn:
                await conn.execute(
                    "UPDATE approval_gates SET expires_at=now()-interval '1 second' "
                    "WHERE request_id=%s AND gate_id='finance'",
                    (row["id"],),
                )
        else:
            settings = c["holder"][0]
            c["holder"][0] = settings.model_copy(
                update={
                    "auth_credentials": [
                        i.model_copy(update={"active": False}) if i.user_id == "lead" else i
                        for i in settings.auth_credentials
                    ]
                }
            )
    await drive(c, row["id"])
    state = c["store"].snapshot(c["tenant"])
    assert not state["orders"] and not state["seats"] and not state["refunds"]
    assert state["balance_cents"] == 10000000
    assert all(e["entry_type"] == "opening" for e in (await ledger(c))["items"])


async def test_real_ledger_pagination_and_database_delete_protection(procurement):
    from apps.mockcorp.procurement import issue_quote
    from apps.mockcorp.service import MockCorp

    c = procurement
    # Supplier domain fixture uses real transactions/receipts, no client payment route bypass.
    money = MockCorp(c["store"], c["store"].settings)
    for n in range(5):
        q = issue_quote(
            c["store"].settings.provider_grant_secret.get_secret_value(), c["tenant"], "ci-seat", 1
        )
        reply = money.execute(
            c["tenant"],
            "money.create_order",
            {"item": "ci-seat", "quantity": 1, "unit_price_cents": 5500, "quote": q["quote"]},
            key="pagination-" + str(n),
            actor="fixture:supplier-domain",
        )
        assert reply.status == 201, reply.body
    first = await ledger(c, limit=2)
    rows, cursor = first["items"], first["next_after_id"]
    while cursor:
        response = await c["client"].get(
            "/v1/procurement/ledger",
            headers=auth("finance"),
            params={"limit": 2, "after_id": cursor},
        )
        assert response.status_code == 200, response.text
        page = response.json()
        rows.extend(page["items"])
        cursor = page["next_after_id"]
    assert len(rows) == 6 and len({r["id"] for r in rows}) == 6
    assert sum(r["amount_cents"] for r in rows) == rows[-1]["balance_after_cents"] == 9972500
    async with c["service"].connection() as conn:
        with pytest.raises(Exception, match="append_only_financial_record"):
            await conn.execute("DELETE FROM mockcorp_ledger WHERE tenant=%s", (c["tenant"],))
    assert len((await ledger(c))["items"]) == 6
