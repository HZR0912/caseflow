"""Round-one real browser checks. Run with scripts.verify_integration in a no-.env copy."""

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from psycopg import sql

from tests.p7_browser_acceptance import ROOT
from tests.t15_allocation_unknown_browser import (
    SupplierProxy,
    T15BrowserApplication,
    seed_personnel,
)
from tests.test_aftercare_rebind_intake import aftercare, credentials
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["aftercare", "closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def digest(value):
    return hashlib.sha256(str(value).encode()).hexdigest()[:12]


async def run_browser(cfg):
    result = await asyncio.to_thread(
        subprocess.run,
        [shutil.which("node"), str(ROOT / "scripts/rollback_aftercare_browser.mjs")],
        env={**os.environ, "CASEFLOW_R1_BROWSER": json.dumps(cfg)},
        cwd=ROOT,
        capture_output=True,
        timeout=120,
        check=False,
    )
    timeline = Path(cfg["out"]) / "timeline.json"
    assert result.returncode == 0, f"{cfg['phase']} browser failed; see {timeline}"
    proof = json.loads(timeline.read_text(encoding="utf-8"))
    assert proof["passed"] is True
    return proof


async def capacity(app, seed):
    from core.procurement.intake import free_license_seats, license_usage

    tenant, order = app.c["tenant"], seed["order"]
    async with app.c["service"].connection() as conn:
        row = await (
            await conn.execute(
                "SELECT state->'orders'->%s AS v FROM mockcorp_state WHERE tenant=%s",
                (order, tenant),
            )
        ).fetchone()
        usage = (await license_usage(conn, tenant, [order]))[order]
    return {
        "occupied": usage["occupied"],
        "reserved": usage["reserved"],
        "pending_refund_unoccupied": usage.get("pending_refund", 0),
        "refunded_seat_count": usage.get("refunded_count", 0),
        "legacy_frozen": usage.get("legacy_frozen", False),
        "allocatable_remaining": free_license_seats(row["v"]["quantity"], usage),
    }


async def detail_browser(cfg, artifacts, shots, *, kind, actor, rid, name, **kwargs):
    output, screens = artifacts / name, shots / name
    output.mkdir()
    screens.mkdir()
    template = json.loads((artifacts / "timeline.json").read_text(encoding="utf-8"))["detailHash"]
    return await run_browser(
        {
            **cfg,
            **kwargs,
            "action": "detail",
            "kind": kind,
            "actor": actor,
            "detailHash": template.replace("{id}", rid),
            "out": str(output),
            "shots": str(screens),
        }
    )


async def db_frame(c):
    # Full-table counts in the verifier's private DB, consistent across related rows.
    async with c["service"].connection() as connection, connection.transaction():
        await connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        tables = await (
            await connection.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename"
            )
        ).fetchall()
        counts = {}
        for row in tables:
            name = row["tablename"]
            if name == "execution_runs" or any(
                x in name for x in ("approval", "turn", "event", "receipt", "effect", "ledger")
            ):
                result = await (
                    await connection.execute(
                        sql.SQL("SELECT count(*) AS n FROM {}").format(sql.Identifier(name))
                    )
                ).fetchone()
                counts[name] = result["n"]
        return counts


async def money_receipts(app, *operations):
    async with app.c["service"].connection() as conn:
        rows = await (
            await conn.execute(
                "SELECT key, status_code, response FROM mockcorp_receipts WHERE tenant=%s "
                "AND response->>'operation'=ANY(%s) ORDER BY key",
                (app.c["tenant"], list(operations)),
            )
        ).fetchall()
    return rows


async def paid_pair(app, artifacts, *, attach=True, quantity=2):
    c, purpose = app.c, "验收两席研发构建"
    store, tenant = c["store"], c["tenant"]
    opening = store.snapshot(tenant)
    before_ledger = store.ledger(tenant)["items"]
    row = (
        await app.browser(
            "submit", purpose=purpose, lines=[{"item_id": "ci-seat", "quantity": quantity}]
        )
    )["submission"]
    root = row["id"]
    app.request_ids.append(root)
    await app.browser("approve", "lead", root, purpose=purpose)
    final = await app.until(root, "blocked")
    assert final["procurement_result"]["status"] == "purchased_unassigned"
    after = store.snapshot(tenant)
    [order] = set(after["orders"]) - set(opening["orders"])
    p = 5500
    new = [e for e in store.ledger(tenant)["items"] if e not in before_ledger]
    [debit] = new
    save(
        artifacts / "payment.json",
        {
            "initial": opening["balance_cents"],
            "unit": p,
            "debit": debit["amount_cents"],
            "quantity": quantity,
            "paid_balance": after["balance_cents"],
            "ledger_before": len(before_ledger),
            "ledger_after": len(before_ledger) + len(new),
            "order_digest": hashlib.sha256(order.encode()).hexdigest()[:12],
        },
    )
    assert (debit["order_id"], debit["entry_type"], debit["amount_cents"]) == (
        order,
        "purchase",
        -quantity * p,
    )
    assert after["balance_cents"] == opening["balance_cents"] - quantity * p
    assert not [s for s in after["seats"].values() if s["order_id"] == order]
    seed = {"root": root, "order": order, "p": p}
    if attach:
        await link_source(app, seed)
    return seed


async def link_source(app, seed):
    from tests.test_seat_refund_intake import source

    c, root, order = app.c, seed["root"], seed["order"]
    # Register this real paid root in an employee conversation (fixture seed only).
    await source(c, {"id": root}, order, unassigned_count=1)
    async with c["service"].connection() as conn:
        linked = await (
            await conn.execute(
                "SELECT session_id FROM assistant_submissions WHERE request_id=%s", (root,)
            )
        ).fetchall()
    [link] = linked
    seed["sid"] = str(link["session_id"])


async def consume_one_stock_seat(app, seed, artifacts, browser):
    from tests.test_t14_paid_allocation_integration import batch_body

    while not (artifacts / "stock-target-saved.json").exists():
        if browser.done():
            return
        await asyncio.sleep(0.1)
    assert (await capacity(app, seed))["allocatable_remaining"] == 3
    payload = batch_body(seed["order"], ["peer"])
    del payload["allocation_order_id"]
    key = str(uuid4())
    response = await app.client.post(
        "/v1/procurement/requests", headers={**auth("hr"), "Idempotency-Key": key}, json=payload
    )
    assert response.is_success, response.text
    rid = response.json()["id"]
    app.request_ids.append(rid)
    await app.browser("approve", "lead", rid, purpose="研发")
    await app.until(rid, "succeeded", actor="hr")
    after = await capacity(app, seed)
    assert after["allocatable_remaining"] == 2 and after["occupied"] == 1
    save(artifacts / "stock-changed.json", {**after, "request_key_digest": digest(key)})


async def bind_initial(app, seed, artifacts, *, rebind=False):
    from tests.test_p7_procurement_integration import decide, detail
    from tests.test_t14_paid_allocation_integration import batch_body

    base = f"/v1/procurement/requests/{seed['root']}"
    person, actor = ("peer", "emp") if rebind else ("emp", "emp")
    body = batch_body(seed["order"], [person])
    preview = await app.client.post(base + "/allocation-preview", headers=auth(actor), json=body)
    assert preview.status_code == 200, preview.text[:350]
    payload = body
    response = await app.client.post(
        base + "/revise", headers={**auth(actor), "Idempotency-Key": str(uuid4())}, json=payload
    )
    assert response.status_code == 200, response.text[:350]
    rid = response.json()["id"]
    app.request_ids.append(rid)
    http = {"client": app.client}
    child = await detail(http, rid, "emp")
    decision = await decide(http, rid, child["plan_hash"], child["current_gate"], "lead")
    assert decision.status_code == 200, decision.text[:350]
    await app.until(rid, "succeeded")
    state = app.c["store"].snapshot(app.c["tenant"])
    [seat] = [s for s in state["seats"].values() if s["order_id"] == seed["order"]]
    assert seat["active"] and state["balance_cents"] == 9989000
    assert len(app.c["store"].ledger(app.c["tenant"])["items"]) == 2
    assert "mcp_tool_completed tool=money.bind_seat status=201" in (
        app.output / "worker.log"
    ).read_text(encoding="utf-8")
    save(
        artifacts / "active-seed.json",
        {
            "active": 1,
            "free": 1,
            "balance_cents": 9989000,
            "ledger_rows": 2,
            "bind": "MCP stdio 201",
            "seat_digest": hashlib.sha256(seat["id"].encode()).hexdigest()[:12],
        },
    )
    seed["seat"] = seat["id"]


async def settle_b1(app, seed, artifacts):
    c = app.c
    tenant, store = c["tenant"], c["store"]
    async with c["service"].connection() as conn:
        rows = await (
            await conn.execute(
                "SELECT id FROM approval_requests WHERE tenant=%s AND id<>%s",
                (tenant, seed["root"]),
            )
        ).fetchall()
    [child] = rows
    rid = str(child["id"])
    app.request_ids.append(rid)
    before = store.ledger(tenant)["items"]
    for actor in ("lead", "finance"):
        await app.browser("approve", actor, rid, purpose="验收退回一席未分配许可")
        if actor == "lead":
            await app.until(rid, "awaiting_approval", "finance")
            assert store.ledger(tenant)["items"] == before
    await app.until(rid, "succeeded")
    state = store.snapshot(tenant)
    entries = store.ledger(tenant)["items"]
    [credit] = [e for e in entries if e not in before]
    order = state["orders"][seed["order"]]
    save(
        artifacts / "settled.json",
        {
            "credit": credit["amount_cents"],
            "type": credit["entry_type"],
            "final_balance": state["balance_cents"],
            "refunded_count": order.get("refunded_seat_count"),
            "ledger_rows": len(entries),
            "refunds": len(state["refunds"]),
        },
    )
    assert (credit["order_id"], credit["amount_cents"], credit["entry_type"]) == (
        seed["order"],
        seed["p"],
        "refund",
    )
    assert len(state["refunds"]) == 1 and order["refunded_seat_count"] == 1
    [receipt] = await money_receipts(app, "money.refund")
    assert receipt["status_code"] == 201 and receipt["key"] == credit["idempotency_key"]
    save(artifacts / "refund-receipt.json", {"status": 201, "key_digest": digest(receipt["key"])})
    assert state["balance_cents"] == 10_000_000 - seed["p"]
    measured = await capacity(app, seed)
    assert measured["allocatable_remaining"] == measured["refunded_seat_count"] == 1
    save(artifacts / "settled-capacity.json", measured)


async def advance_b2(app, cfg, seed, artifacts, shots):
    c, root = app.c, seed["root"]
    tenant = c["tenant"]

    async def control(kind, actor, rid, name, **kwargs):
        return await detail_browser(
            cfg, artifacts, shots, kind=kind, actor=actor, rid=rid, name=name, **kwargs
        )

    async def child():
        async with c["service"].connection() as conn:
            rows = await (
                await conn.execute("SELECT id FROM approval_requests WHERE tenant=%s", (tenant,))
            ).fetchall()
        [new] = {str(r["id"]) for r in rows} - set(app.request_ids)
        app.request_ids.append(new)
        return new

    async def reviews():
        r = await app.client.get(
            f"/v1/procurement/requests/{root}/seat-refunds", headers=auth("finance")
        )
        assert r.status_code == 200
        return r.json()

    rid = await child()
    if cfg["phase"] == "rebind":
        from tests.test_p7_procurement_integration import decide, detail

        http = {"client": app.client}
        child_view = await detail(http, rid, "plain_finance")
        operations = [step["operation"] for step in child_view["snapshot"]["plan"]["steps"]]
        assert operations == ["money.rebind_seat"]
        before_ledger = c["store"].ledger(tenant)["items"]
        before_balance = c["store"].snapshot(tenant)["balance_cents"]

        async def gates():
            async with c["service"].connection() as conn:
                return await (
                    await conn.execute(
                        "SELECT * FROM approval_gates WHERE request_id=%s ORDER BY ordinal", (rid,)
                    )
                ).fetchall()

        denial = {}
        before_gates = await gates()
        assert before_gates
        before_denial = await db_frame(c)
        for actor, expected in (("emp", 404), ("finance", 403)):
            readable = await app.client.get(f"/v1/approval-requests/{rid}", headers=auth(actor))
            assert readable.status_code == (404 if actor == "emp" else 200), readable.text
            busy_retries = 0
            for attempt in range(8):
                response = await decide(
                    http, rid, child_view["plan_hash"], child_view["current_gate"], actor
                )
                if (response.status_code, response.json().get("detail")) != (
                    409,
                    "approval_busy_retry",
                ) or attempt == 7:
                    break
                busy_retries += 1
                await asyncio.sleep(0.25)
            denial[actor] = {
                "busy_retries": busy_retries,
                "read": readable.status_code,
                "status": response.status_code,
                "code": response.json().get("detail"),
            }
            assert response.status_code == expected, denial
        after_denial = await db_frame(c)
        unchanged = {
            name: before_denial[name]
            for name in before_denial
            if name == "execution_runs" or any(k in name for k in ("decision", "receipt", "effect"))
        }
        assert {"execution_runs", "mockcorp_receipts", "mockcorp_asset_effects"} <= unchanged.keys()
        assert all(after_denial[name] == count for name, count in unchanged.items())
        assert await gates() == before_gates
        saved = await detail(http, rid, "plain_finance")
        assert saved["status"] == child_view["status"] == "awaiting_approval"
        save(artifacts / "self-approval-denials.json", {"actors": denial, "unchanged": unchanged})
        await control("approve", "plain_finance", rid, "independent-approval")
        await app.until(rid, "succeeded", actor="plain_finance")
        logs = (app.output / "worker.log").read_text(encoding="utf-8")
        assert "mcp_tool_completed tool=money.rebind_seat status=200" in logs
        snap = c["store"].snapshot(tenant)
        assert c["store"].ledger(tenant)["items"] == before_ledger
        assert snap["balance_cents"] == before_balance == 9989000
        assert snap["seats"][seed["seat"]]["active"] is True
        found = await detail(http, root, "emp")
        projection = (found.get("business") or {}).get("delivery") or found["procurement_result"]
        [hist] = projection["historical_deliveries"]
        [holder] = projection["current_holders"]
        assert (hist["seat_id"], hist["person_id"]) == (seed["seat"], None)
        lead_view = await detail(http, root, "lead")
        lead_projection = (lead_view.get("business") or {}).get("delivery") or lead_view[
            "procurement_result"
        ]
        [lead_hist] = lead_projection["historical_deliveries"]
        assert lead_hist == dict(hist, person_id="peer")
        assert lead_projection["current_holders"] == [holder]
        assert (holder["seat_id"], holder["person_id"], holder["status"]) == (
            seed["seat"],
            "emp",
            "verified",
        )
        assert projection["allocatable_remaining"]["quantity"] == 1
        measured = await capacity(app, seed)
        assert measured["allocatable_remaining"] == 1
        await control(
            "projection",
            "emp",
            root,
            "rebind-projection-employee",
            free=1,
            historical="不可见",
            holder="emp",
        )
        await control(
            "projection",
            "lead",
            root,
            "rebind-projection-supervisor",
            historical="peer",
            holder="emp",
        )
        save(
            artifacts / "rebound.json",
            {
                "denials": denial,
                "mcp_status": 200,
                "ledger_rows": len(before_ledger),
                "balance": before_balance,
                "historical": ["peer"],
                "current": ["emp"],
                "seat_digest": digest(seed["seat"]),
                "capacity": measured,
            },
        )
        return
    preserved = await money_receipts(app, "money.create_order", "money.bind_seat")
    assert {row["response"]["operation"] for row in preserved} == {
        "money.create_order",
        "money.bind_seat",
    }
    assert not await money_receipts(app, "money.refund")
    await control("approve", "plain_finance", rid, "stop-approval")
    await app.until(rid, "succeeded", actor="finance")
    assert "mcp_tool_completed tool=money.unbind_seat status=200" in (
        app.output / "worker.log"
    ).read_text(encoding="utf-8")
    state = c["store"].snapshot(tenant)
    order = state["orders"][seed["order"]]
    assert not state["seats"][seed["seat"]]["active"] and order.get("refunded_seat_count", 0) == 0
    assert state["balance_cents"] == 9989000 and len(c["store"].ledger(tenant)["items"]) == 2
    view = await reviews()
    [review] = view["reviews"]
    assert review["can_resolve"] is True
    assert len((await reviews())["reviews"]) == 1
    async with c["service"].connection() as conn:
        n = await (
            await conn.execute(
                "SELECT count(*) AS n FROM procurement_manual_reviews WHERE tenant=%s", (tenant,)
            )
        ).fetchone()
    assert n["n"] == 1
    stopped = await capacity(app, seed)
    assert stopped["pending_refund_unoccupied"] == 1
    assert stopped["allocatable_remaining"] == 1 and stopped["refunded_seat_count"] == 0
    await control("projection", "emp", root, "stopped-projection", free=1, refunded=0)
    review_path = f"/v1/procurement/manual-reviews/{review['review_id']}/resolve"
    denial = {}
    for actor, amount, status in (("emp", 4800, 403), ("lead", 4800, 403), ("finance", 5501, 409)):
        if actor == "emp":
            await control("cannot-resolve", actor, root, "employee-no-resolution")
        response = await app.client.post(
            review_path,
            headers={**auth(actor), "Idempotency-Key": str(uuid4())},
            json={
                "expected_version": review["version"],
                "decision": "approve",
                "amount_cents": amount,
                "reason": "验收权限与金额上限",
            },
        )
        assert response.status_code == status, response.text
        denial[actor] = {"status": response.status_code, "code": response.json().get("detail")}
    assert (await reviews())["reviews"] == [review]
    assert await capacity(app, seed) == stopped
    save(artifacts / "pre-resolution.json", {"capacity": stopped, "denials": denial})
    save(
        artifacts / "stopped.json",
        {
            "inactive": True,
            "refunds": 0,
            "balance": 9989000,
            "review_count": 1,
            "ledger_rows": 2,
            "mcp_unbind_status": 200,
        },
    )
    await control("resolve", "finance", root, "resolution", amount=4800)
    payout = await child()
    await app.browser("approve", "lead", payout, purpose="验收核对已付席位")
    await app.until(payout, "awaiting_approval", "finance", actor="finance")
    from tests.test_p7_procurement_integration import decide, detail

    live = {"client": app.client}
    refund_view = await detail(live, payout, "limited")
    denied = await decide(
        live, payout, refund_view["plan_hash"], refund_view["current_gate"], "finance"
    )
    assert denied.status_code == 403, denied.text
    save(
        artifacts / "resolver-cannot-approve.json",
        {"status": denied.status_code, "code": denied.json().get("detail")},
    )
    assert c["store"].snapshot(tenant)["balance_cents"] == 9989000
    await app.browser("approve", "limited", payout, purpose="验收核对已付席位")
    await app.until(payout, "succeeded", actor="finance")
    state = c["store"].snapshot(tenant)
    order = state["orders"][seed["order"]]
    assert order["refunded_seat_count"] == 1 and order["refunded_seat_ids"] == [seed["seat"]]
    assert not state["seats"][seed["seat"]]["active"]
    entries = c["store"].ledger(tenant)["items"]
    [refund] = [x for x in entries if x["entry_type"] == "refund"]
    assert (
        len(entries) == 3 and refund["amount_cents"] == 4800 and state["balance_cents"] == 9993800
    )
    assert await money_receipts(app, "money.create_order", "money.bind_seat") == preserved
    [receipt] = await money_receipts(app, "money.refund")
    assert receipt["status_code"] == 201 and receipt["key"] == refund["idempotency_key"]
    assert receipt["response"]["result"]["seat_ids"] == [seed["seat"]]
    assert len(state["refunds"]) == 1
    save(
        artifacts / "refunded.json",
        {
            "inactive": True,
            "refunded_count": 1,
            "refunded_seat_digest": digest(seed["seat"]),
            "balance": 9993800,
            "refund": 4800,
            "ledger_rows": 3,
            "refund_receipt_key_digest": digest(receipt["key"]),
            "preserved_receipts": [digest(row["key"]) for row in preserved],
        },
    )
    await control("observe", "finance", root, "posted")
    await verify_refunded_seat_cannot_revive(app, cfg, seed, artifacts, shots, rid, entries)
    await verify_final_b2_capacity(app, seed, artifacts, entries)


async def seed_restore_foundation(app):
    """Give the generic two-stage restore request a real, non-financial foundation."""
    from apps.mockcorp.service import MockCorp

    c = app.c
    tenant, store = c["tenant"], c["store"]
    users = {row["username"]: row["id"] for row in store.snapshot(tenant)["users"].values()}
    for system, person in (
        ("identity", "emp"),
        ("code", "emp"),
        ("ticket", "emp"),
        ("ticket", "peer"),
    ):
        uid = users[f"proc_{person}"]
        account = await app.client.put(
            "/v1/assets/accounts",
            headers=auth("security"),
            json={
                "system": system,
                "external_id": uid,
                "identity_user_id": uid,
                "department_id": "front",
                "kind": "personnel",
                "protected": False,
                "receive_eligible": True,
                "expected_version": 0,
                "sessions_complete": True,
            },
        )
        assert account.status_code == 200, account.text
        link = await app.client.put(
            "/v1/assets/mappings",
            headers=auth("security"),
            json={"system": system, "external_id": uid, "person_id": person, "expected_version": 0},
        )
        assert link.status_code == 200, link.text
    ticket = MockCorp(store, store.settings).execute(
        tenant,
        "ticket.create_ticket",
        {
            "project_id": c["refs"]["front", "project_id"],
            "title": "Restore control ticket",
            "assignee_id": users["proc_emp"],
        },
        key=str(uuid4()),
        actor="seed:isolated-test",
    )
    assert ticket.status == 201, ticket.body
    return ticket.body["result"]["id"], users["proc_emp"], users["proc_peer"]


async def verify_refunded_seat_cannot_revive(app, cfg, seed, artifacts, shots, stop, ledger):
    from core.access_lifecycle.undo import preflight
    from core.assets.evidence import successful_effect

    from tests.test_access_lifecycle_integration import body_for
    from tests.test_mcp_asset_integration import action
    from tests.test_p7_procurement_integration import decide

    c = app.c
    tenant, store = c["tenant"], c["store"]
    state = store.snapshot(tenant)
    async with c["service"].connection() as conn:
        [receipt] = await (
            await conn.execute(
                "SELECT receipt_key FROM mockcorp_asset_effects WHERE tenant=%s AND request_id=%s "
                "AND operation='money.unbind_seat'",
                (tenant, stop),
            )
        ).fetchall()
        effect, original = await successful_effect(
            conn, c["service"].cipher, tenant, receipt["receipt_key"]
        )
        assert any(change["id"] == seed["seat"] for change in effect["changes"])
        undo_guard = await preflight(conn, tenant, effect)
        assert undo_guard == "asset_restore_capacity_unavailable"

    out, screens = artifacts / "refunded-seat-rebind", shots / "refunded-seat-rebind"
    out.mkdir()
    screens.mkdir()
    await run_browser(
        {**cfg, "phase": "refunded-seat-rebind", "out": str(out), "shots": str(screens)}
    )
    ticket, sender, receiver = await seed_restore_foundation(app)
    snapshot = await app.client.post(
        "/v1/assets/inventories", headers=auth("finance"), json={"person_id": "emp"}
    )
    assert snapshot.status_code == 200, snapshot.text
    inventory = snapshot.json()
    assert inventory["complete"], {key: val["status"] for key, val in inventory["systems"].items()}
    sid = inventory["id"]
    undo = await body_for(
        {"client": app.client},
        snapshot.json(),
        mode="role_change",
        selected=[{"system": "money", "resource_id": effect["resource_id"]}],
    )
    rejected = await app.client.post(
        "/v1/access-lifecycle/dry-run",
        headers=auth("finance"),
        json={**undo, "undo_request_id": stop},
    )
    undo_status = (rejected.status_code, rejected.json().get("detail"))
    assert undo_status == (409, "lifecycle_undo_source_mismatch"), rejected.text
    restore = {
        "actions": [
            action(
                inventory,
                "ticket.transfer_assignee",
                "ticket",
                ticket,
                sender,
                receiver_account_id=receiver,
            ),
            {
                "operation": "money.restore_asset",
                "arguments": {
                    "snapshot_id": sid,
                    "person_id": "emp",
                    "resource_id": effect["resource_id"],
                    "expected_version": effect["after_version"],
                    "source_account_id": original["source_account_id"],
                    "source_key": receipt["receipt_key"],
                    "source_request_id": stop,
                },
            },
        ]
    }
    preview = await app.client.post(
        "/v1/assets/operations/preview", headers=auth("finance"), json=restore
    )
    restore_result = {"preview_status": preview.status_code}
    if preview.is_success:
        plan = preview.json()
        key = str(uuid4())
        sent = await app.client.post(
            "/v1/assets/operations",
            headers={**auth("finance"), "Idempotency-Key": key},
            json={
                **restore,
                "auto_execute": True,
                "confirmed_plan_digest": plan["confirmation_digest"],
                "auto_confirmation": plan["auto_confirmation"],
            },
        )
        assert sent.is_success, sent.text
        restore_id = sent.json()["id"]
        app.request_ids.append(restore_id)
        live = {"client": app.client}
        for gate, actor in (("foundation", "lead"), ("access", "plain_finance")):
            child = await app.until(restore_id, "awaiting_approval", gate, actor="finance")
            approved = await decide(live, restore_id, child["plan_hash"], gate, actor)
            assert approved.status_code == 200, approved.text
        blocked = await app.until(restore_id, "blocked", actor="finance")
        step = next(
            step
            for step in blocked["execution"]["steps"]
            if step["operation"] == "money.restore_asset"
        )
        # The worker normalizes unlisted supplier errors; use the keyed supplier log for the reason.
        assert step["code"] == "http_409", step["code"]
        async with c["service"].connection() as conn:
            [failure] = await (
                await conn.execute(
                    "SELECT status_code,error_code FROM mockcorp_oplog WHERE tenant=%s "
                    "AND operation='money.restore_asset' AND idempotency_key=%s AND NOT dry_run",
                    (tenant, step["key"]),
                )
            ).fetchall()
            assert failure == {
                "status_code": 409,
                "error_code": "asset_restore_capacity_unavailable",
            }
            new_effects = await (
                await conn.execute(
                    "SELECT 1 FROM mockcorp_asset_effects WHERE tenant=%s "
                    "AND request_id=%s AND operation='money.restore_asset'",
                    (tenant, restore_id),
                )
            ).fetchall()
            assert not new_effects
        assert not await money_receipts(app, "money.restore_asset")
        restore_result.update(
            status=409,
            code=failure["error_code"],
            worker_code=step["code"],
            key_digest=digest(key),
            supplier_key_digest=digest(step["key"]),
        )
        await detail_browser(
            cfg,
            artifacts,
            shots,
            kind="restore-blocked",
            actor="finance",
            rid=restore_id,
            name="restore-blocked",
        )
    else:
        code = preview.json().get("detail")
        assert (preview.status_code, code) == (409, "asset_restore_capacity_unavailable"), (
            preview.text
        )
        restore_result["code"] = code
    after = store.snapshot(tenant)
    assert all(
        after[name] == state[name] for name in ("orders", "seats", "refunds", "balance_cents")
    )
    assert store.ledger(tenant)["items"] == ledger
    assert not after["seats"][seed["seat"]]["active"]
    save(
        artifacts / "refunded-seat-no-revival.json",
        {
            "seat_digest": digest(seed["seat"]),
            "restore": restore_result,
            "lifecycle_undo": {
                "status": undo_status[0],
                "code": undo_status[1],
                "preflight": undo_guard,
            },
            "inactive": True,
            "balance": state["balance_cents"],
            "ledger_rows": len(ledger),
        },
    )


async def verify_final_b2_capacity(app, seed, artifacts, ledger):
    from tests.test_t14_paid_allocation_integration import batch_body

    c, order, stopped_seat = app.c, seed["order"], seed["seat"]
    tenant, store = c["tenant"], c["store"]
    path = "/v1/procurement/requests"

    async def allocate(person):
        payload = batch_body(order, [person])
        del payload["allocation_order_id"]
        key = str(uuid4())
        response = await app.client.post(
            path, headers={**auth("hr"), "Idempotency-Key": key}, json=payload
        )
        return response, digest(key)

    assert (await capacity(app, seed))["allocatable_remaining"] == 1
    created, key = await allocate("peer")
    assert created.is_success, created.text
    allocated = created.json()["id"]
    app.request_ids.append(allocated)
    await app.browser("approve", "lead", allocated, purpose="研发")
    await app.until(allocated, "succeeded", actor="hr")
    state = store.snapshot(tenant)
    [active] = [
        seat for seat in state["seats"].values() if seat["order_id"] == order and seat["active"]
    ]
    assert active["id"] != stopped_seat
    assert state["users"][active["user_id"]]["username"] == "proc_peer"
    assert not state["seats"][stopped_seat]["active"]
    assert state["orders"][order]["refunded_seat_ids"] == [stopped_seat]
    final = await capacity(app, seed)
    assert final == {
        "occupied": 1,
        "reserved": 0,
        "pending_refund_unoccupied": 0,
        "refunded_seat_count": 1,
        "legacy_frozen": False,
        "allocatable_remaining": 0,
    }
    before_denial = await db_frame(c)
    denied, denial_key = await allocate("lead")
    code = denied.json().get("detail")
    assert (denied.status_code, code) == (409, "procurement_reuse_license_capacity_changed"), (
        denied.text
    )
    after_denial = await db_frame(c)
    for name in (
        "approval_requests",
        "execution_runs",
        "mockcorp_receipts",
        "mockcorp_asset_effects",
    ):
        assert after_denial[name] == before_denial[name]
    assert store.ledger(tenant)["items"] == ledger and store.snapshot(tenant) == state
    save(
        artifacts / "final-capacity.json",
        {
            **final,
            "approval_status": created.status_code,
            "key_digest": key,
            "active_seat_digest": digest(active["id"]),
            "holder": "peer",
            "denial_status": denied.status_code,
            "denial_code": code,
            "denial_key_digest": denial_key,
        },
    )


def live_app(procurement):
    app = T15BrowserApplication(procurement)
    app.env.update(
        MOCKCORP_TRANSPORT="mcp_stdio",
        NO_PROXY="127.0.0.1,localhost,::1",
        PLANNING_PROVIDERS="[]",
        ASSISTANT_MODEL_ENABLED="false",
        ASSISTANT_BUDGET_USD="0",
        MOCKCORP_PROVIDER_GRANT_SECRET=app.env["PROVIDER_GRANT_SECRET"],
    )
    return app


async def prepare_unknown(app, seed, proxy, artifacts):
    from tests.test_p7_procurement_integration import decide, detail
    from tests.test_t14_paid_allocation_integration import batch_body

    root, order = seed["root"], seed["order"]
    base = f"/v1/procurement/requests/{root}"
    auth_headers = {**auth("emp"), "Idempotency-Key": str(uuid4())}
    body = batch_body(order, ["emp"])
    preview = await app.client.post(base + "/allocation-preview", headers=auth("emp"), json=body)
    assert preview.status_code == 200, preview.text
    submitted = await app.client.post(base + "/revise", headers=auth_headers, json=body)
    assert submitted.status_code == 200, submitted.text
    batch = submitted.json()["id"]
    app.request_ids.append(batch)
    live = {"client": app.client}
    view = await detail(live, batch, "emp")
    proxy.interrupt = "before_commit"
    decision = await decide(live, batch, view["plan_hash"], view["current_gate"], "lead")
    assert decision.status_code == 200, decision.text
    blocked = await app.until(batch, "blocked", actor="emp")
    [step] = blocked["execution"]["steps"]
    assert step["operation"] == "money.bind_seat" and step["outcome_unknown"] is True
    [lost] = [call for call in proxy.calls if call.get("fault") == "before_commit"]
    assert lost["forwarded"] is False
    save(
        artifacts / "allocation-unknown.json",
        {
            "effect": step["operation"],
            "code": step["code"],
            "attempts": step["attempts"],
            "key_digest": digest(lost["key"]),
            "forwarded": False,
        },
    )


async def seed_legacy_refund(app, seed, artifacts):
    from apps.mockcorp.service import MockCorp

    c, order = app.c, seed["order"]
    store, tenant = c["store"], c["tenant"]
    key = str(uuid4())
    old = MockCorp(store, store.settings).execute(
        tenant, "money.refund", {"order_id": order, "amount_cents": 6000}, key=key
    )
    assert old.status == 201, old.body
    state = store.snapshot(tenant)
    paid = state["orders"][order]
    assert paid["refunded_cents"] == 6000 and not paid.get("refunded_seat_count")
    assert not paid.get("refunded_seat_ids")
    [receipt] = await money_receipts(app, "money.refund")
    [credit] = [row for row in store.ledger(tenant)["items"] if row["entry_type"] == "refund"]
    assert receipt["key"] == credit["idempotency_key"] == key
    assert (credit["amount_cents"], state["balance_cents"]) == (6000, 9995000)
    measured = await capacity(app, seed)
    assert measured["legacy_frozen"] and measured["allocatable_remaining"] == 0
    assert measured["refunded_seat_count"] == 0
    save(
        artifacts / "legacy-money.json",
        {
            **measured,
            "status": old.status,
            "key_digest": digest(key),
            "refund": credit["amount_cents"],
            "balance": state["balance_cents"],
        },
    )
    return state, store.ledger(tenant)["items"]


async def seed_p5_isolation(app, seed, artifacts):
    from tests.test_aftercare_rebind_intake import attach
    from tests.test_d2_assistant_integration import new
    from tests.test_p5_onboarding_integration import p5_body, submit

    live = {**app.c, "client": app.client}
    body, _ = await p5_body(live)
    row = await submit(live, body)
    p5 = row["id"]
    app.request_ids.append(p5)
    sid = await new(live, "procurement")
    await attach(app.c, sid, p5)
    seed["p5"] = p5
    seed["sid"] = await new(live, "procurement")
    await attach(app.c, seed["sid"], seed["root"])
    preview = await app.client.post(
        f"/v1/assistant/conversations/{sid}/seat-refunds/preview",
        headers=auth("emp"),
        json={
            "request_id": p5,
            "order_id": seed["order"],
            "reason": "验证入职申请不升级为独立采购退席",
            "seat_ids": [],
            "unassigned_count": 1,
        },
    )
    code = preview.json().get("detail")
    assert (preview.status_code, code) == (409, "seat_aftercare_standalone_purchase_required"), (
        preview.text
    )
    save(artifacts / "p5-isolation.json", {"status": preview.status_code, "code": code})


async def exercise(procurement, phase):
    assert not (ROOT / ".env").exists(), "Use a current source snapshot without .env"
    db = urlsplit(os.environ["DATABASE_URL"])
    assert (db.hostname, db.port) == ("127.0.0.1", 15432) and db.path.startswith(
        "/caseflow_verify_"
    )
    assert os.environ["REDIS_URL"] == "redis://127.0.0.1:16379/12"
    assert os.environ["ASSISTANT_MODEL_ENABLED"] == "false"
    if phase == "rebind":
        credentials(procurement, "emp", role="team_lead")
    app = live_app(procurement)
    dest = Path(os.getenv("CASEFLOW_R2_EVIDENCE", ROOT / "tmp/sol_swarm_plan/acceptance_r2"))
    run = f"{phase}-{uuid4().hex[:10]}"
    artifacts = dest / "artifacts" / run
    shots = dest / "screenshots" / run
    for path in (artifacts, shots):
        path.mkdir(parents=True)
    upstream = httpx.AsyncClient(trust_env=False) if phase == "refund-unknown" else None
    server = proxy = None
    try:
        if upstream is not None:
            proxy = SupplierProxy(upstream, app.supplier_port)
            server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
            await app.start_supplier()
            app.env.update(
                MOCKCORP_TRANSPORT="http",
                MOCKCORP_URL=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}",
            )
            await app.start_api()
            app.start_worker()
        else:
            await app.start()
        assert (await app.client.get("/readyz")).status_code == 200
        asset_phase = phase in {"rebind", "stop-refund"}
        seed = (
            await paid_pair(
                app,
                artifacts,
                attach=phase not in {"rebind", "restore-stock", "refund-legacy"},
                quantity=3 if phase == "restore-stock" else 2,
            )
            if phase in {"b1-intake", "refund-unknown", "refund-legacy", "restore-stock"}
            or asset_phase
            else {}
        )
        legacy = (
            await seed_legacy_refund(app, seed, artifacts) if phase == "refund-legacy" else None
        )
        if legacy is not None:
            await seed_p5_isolation(app, seed, artifacts)
        if proxy is not None:
            await prepare_unknown(app, seed, proxy, artifacts)
        if asset_phase:
            await seed_personnel(app)
            if phase == "rebind":
                async with app.c["service"].connection() as conn, conn.transaction():
                    await conn.execute(
                        "UPDATE mockcorp_accounts SET data=data || %s::jsonb "
                        "WHERE tenant=%s AND system='money'",
                        (json.dumps({"receive_eligible": True}), app.c["tenant"]),
                    )
            await bind_initial(app, seed, artifacts, rebind=phase == "rebind")
            if phase == "rebind":
                ids = list(app.request_ids)
                await app.close()
                credentials(procurement, "emp", role="employee")
                app = live_app(procurement)
                app.request_ids.extend(ids)
                await app.start()
                await link_source(app, seed)
        before = await db_frame(procurement)
        save(artifacts / "before.json", before)
        cfg = {
            **seed,
            "origin": app.url,
            "phase": phase,
            "out": str(artifacts),
            "shots": str(shots),
            "index": hashlib.sha256((ROOT / "apps/web/dist/index.html").read_bytes()).hexdigest(),
        }
        browser = asyncio.create_task(
            asyncio.to_thread(
                subprocess.run,
                [shutil.which("node"), str(ROOT / "scripts/rollback_aftercare_browser.mjs")],
                env={**os.environ, "CASEFLOW_R1_BROWSER": json.dumps(cfg)},
                cwd=ROOT,
                capture_output=True,
                timeout=120,
                check=False,
            )
        )
        try:
            if phase == "restore-stock":
                await consume_one_stock_seat(app, seed, artifacts, browser)
        finally:
            result = await browser
        after = await db_frame(procurement)
        save(artifacts / "after.json", after)
        expected = (
            2
            if phase in {"workspace-submit-first", "workspace-discard-first"}
            else 1
            if phase
            in {
                "workspace-recovery",
                "workspace-not-committed",
                "workspace-successor",
                "workspace-switch",
                "restore-stock",
                "rebind",
                "stop-refund",
                "b1-intake",
            }
            else 0
        )
        assert result.returncode == 0, f"{phase} browser failed; see {artifacts}/timeline.json"
        assert after["approval_requests"] - before["approval_requests"] == expected, artifacts
        assert json.loads((artifacts / "timeline.json").read_text(encoding="utf-8"))["passed"]
        if phase == "b1-intake":
            await settle_b1(app, seed, artifacts)
        elif phase in {"stop-refund", "rebind"}:
            await advance_b2(app, cfg, seed, artifacts, shots)
        if legacy is not None:
            store, tenant = app.c["store"], app.c["tenant"]
            assert (store.snapshot(tenant), store.ledger(tenant)["items"]) == legacy
            assert all(
                after[name] == before[name]
                for name in before
                if any(kind in name for kind in ("receipt", "effect", "ledger", "approval"))
            )
        assert all(process.poll() is None for process in (app.api, app.worker, app.supplier))
    finally:
        try:
            await app.close()
        finally:
            if server is not None:
                server.close()
                await server.wait_closed()
            if upstream is not None:
                await upstream.aclose()
            if phase == "rebind":
                credentials(procurement, "emp", role="employee")


async def test_lead_entry_round_trip(procurement):
    await exercise(procurement, "lead-entry")


async def test_first_session_survives_silent_refresh(procurement):
    await exercise(procurement, "session-race")


@pytest.mark.parametrize(
    "phase",
    [
        "workspace-reset",
        "workspace-recovery",
        "workspace-not-committed",
        "workspace-successor",
        "workspace-submit-first",
        "workspace-discard-first",
        "workspace-switch",
    ],
)
async def test_workspace_boundaries(procurement, phase):
    await exercise(procurement, phase)


async def test_ui_restore_history(procurement):
    await exercise(procurement, "restore-history")


async def test_ui_restore_stock_condition(procurement):
    await exercise(procurement, "restore-stock")


@pytest.mark.parametrize("phase", ["rebind", "stop-refund"])
async def test_active_asset_cases(aftercare, phase):
    await exercise(aftercare, phase)


async def test_paid_b1_employee_intake(procurement):
    await exercise(procurement, "b1-intake")


async def test_unknown_allocation_blocks_seat_refund(procurement):
    await exercise(procurement, "refund-unknown")


async def test_legacy_amount_only_refund_stays_frozen(procurement):
    await exercise(procurement, "refund-legacy")


def verify(args):
    """Run one frozen suite from the coordinator's current no-.env verification copy."""
    assert ROOT.name == "verify_copy" and not (ROOT / ".env").exists()
    work = ROOT.parents[2]
    out = Path(
        os.getenv("CASEFLOW_R2_EVIDENCE", work / "tmp/sol_swarm_plan/acceptance_r2")
    ).resolve()
    env = dict(
        os.environ,
        DATABASE_URL="postgresql://caseflow_verify:isolated_verify_only@127.0.0.1:15432/postgres",
        REDIS_URL="redis://127.0.0.1:16379/12",
        ENV="test",
        PLANNING_PROVIDERS="[]",
        ASSISTANT_MODEL_ENABLED="false",
        ASSISTANT_BUDGET_USD="0",
        NO_PROXY="127.0.0.1,localhost,::1",
        TEMP=str(work / "tmp"),
        TMP=str(work / "tmp"),
        CASEFLOW_R2_EVIDENCE=str(out),
        PYTHONUTF8="1",
    )
    cmd = [sys.executable, "-m", "scripts.verify_integration", *args, "-q", "--tb=short"]
    start = time.monotonic()
    result = subprocess.run(cmd, env=env, cwd=ROOT, capture_output=True, check=False)
    text = result.stdout.decode("utf-8", errors="replace")
    print(text.replace(env["DATABASE_URL"].split("@")[0].split("://")[1], "[masked]"))
    if not text.strip():
        print(result.stderr.decode("utf-8", errors="replace")[-1000:])
    dest = out / "artifacts" / f"verify-{uuid4().hex[:10]}.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    save(
        dest,
        {
            "args": args,
            "exit_code": result.returncode,
            "elapsed_s": round(time.monotonic() - start, 2),
            "summary": [
                x
                for x in text.splitlines()
                if x.startswith(("FAILED tests/", "ERROR tests/", "Isolated verification database"))
                or (" in " in x and x[:1].isdigit())
            ],
        },
    )
    print(dest)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(verify(sys.argv[1:]))
