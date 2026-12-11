"""A late supplier receipt supplements, but never changes, a manual closure."""

import json
from asyncio import create_task, gather, sleep, to_thread, wait_for
from datetime import datetime
from uuid import uuid4

import httpx
import pytest
from apps.mockcorp.service import MockCorp
from psycopg.types.json import Jsonb

from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_operations_integration import facts
from tests.test_p7_procurement_integration import procurement
from tests.test_t15_allocation_unknown_verification_integration import confirm_peer
from tests.test_t16_manual_closure_integration import (
    CONVERSATIONS,
    REQUESTS,
    _approve_batch,
    _buy_unassigned_seats,
    _close,
    _deliver,
    _drop_third_binding,
    _get,
    _ok,
)

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def _pending(c):
    sid, root, order = await _buy_unassigned_seats(c)
    await confirm_peer(c)
    await _deliver(c, root, order, "emp", "lead")
    batch = await _approve_batch(c, root, order, "peer")
    await _drop_third_binding(c, batch)
    async with c["service"].connection() as conn:
        row = await c["service"].row(conn, batch, c["service"].current_subject("hr", c["tenant"]))
        plan = c["service"].cipher.open(row["execution_payload"], c["tenant"], batch)
        [step] = [s for s in plan.steps if s.operation == "money.bind_seat"]
        run = await (
            await conn.execute("SELECT journal FROM execution_runs WHERE request_id=%s", (batch,))
        ).fetchone()
    [entry] = [e for e in run["journal"]["steps"] if e["step_id"] == step.id]
    return (
        sid,
        root,
        dict(
            order_id=order,
            person_id="peer",
            user_id=step.arguments["user_id"],
            batch_request_id=batch,
            step_id=step.id,
            receipt_key=entry["key"],
        ),
    )


async def _supplier_commit(c, evidence):
    """Commit the in-flight binding in the real supplier store, independently of CaseFlow."""
    supplier = MockCorp(c["store"], c["store"].settings)
    result = await to_thread(
        supplier.execute,
        c["tenant"],
        "money.bind_seat",
        {field: evidence[field] for field in ("order_id", "user_id")},
        key=evidence["receipt_key"],
        actor="supplier:isolated-late-delivery",
    )
    assert result.status == 201
    assert "delivered_at" not in result.body["result"]
    return result.body


async def _receipt_response(c, evidence, response):
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE mockcorp_receipts SET response=%s WHERE tenant=%s AND key=%s",
            (Jsonb(response), c["tenant"], evidence["receipt_key"]),
        )


async def _record(c, root, who="security"):
    return await c["client"].post(f"{REQUESTS}/{root}/late-receipts", headers=auth(who))


def _scan(*, checked=1, recorded=0, duplicate=0, unmatched=0):
    return dict(checked=checked, recorded=recorded, duplicate=duplicate, unmatched=unmatched)


def _safe(value):
    clean = "cf7:" not in json.dumps(value, default=str)
    assert clean, "response or activity history contains an internal execution credential"
    return value


async def _closure_row(c, root):
    async with c["service"].connection() as conn:
        return await (
            await conn.execute(
                "SELECT * FROM procurement_manual_closures WHERE request_id=%s", (root,)
            )
        ).fetchone()


async def test_late_receipt_counts_third_seat_without_reopening_or_supplier_writes(procurement):
    c = procurement
    sid, root, body = await _pending(c)
    _ok(await _close(c, root))
    saved = await _closure_row(c, root)
    await _supplier_commit(c, body)
    before = await facts(c, root)
    path = f"/v1/approval-requests/{root}"
    assert not (await _get(c, path))["can_check_late_receipts"]
    assert (await _get(c, path, "security"))["can_check_late_receipts"] is True

    response = await _record(c, root)
    assert response.status_code == 200, "late receipt must be accepted on the closed root"
    detail = _safe(response.json())
    assert detail["late_receipt_result"] == _scan(recorded=1)
    assert detail["can_check_late_receipts"] is False
    closure = detail["manual_closure"]
    assert (closure["expected_seats"], closure["delivered_seats"], closure["unverified_seats"]) == (
        3,
        2,
        1,
    )
    assert (closure["current_delivered_seats"], closure["current_unverified_seats"]) == (3, 0)
    assert detail["procurement_result"]["delivered_seats"] == 2
    [late] = closure["late_receipts"]
    assert late["delivered_at"] is None
    assert datetime.fromisoformat(late["received_at"]).utcoffset() is not None
    assert (await _get(c, path))["can_check_late_receipts"] is False
    assert "receipt_key" not in late
    assert await _closure_row(c, root) == saved

    for request in (root, body["batch_request_id"]):
        closed_detail = _safe(await _get(c, f"/v1/approval-requests/{request}"))
        for capability in (
            "can_decide",
            "can_revise",
            "can_check_allocation",
            "can_check_late_receipts",
            "can_manual_close",
            "can_return_correction",
        ):
            assert closed_detail[capability] is False
        for scope in ("allocation_scope", "revision_scope"):
            assert closed_detail[scope] == {
                "available": False,
                "reason": "reconciliation_already_closed",
            }
    assert await _get(c, f"{CONVERSATIONS}/{sid}/unfinished") == {"items": []}
    after = await facts(c, root)
    for field in (
        "parent",
        "gates",
        "requests",
        "relations",
        "operations",
        "supplier",
        "ledger",
        "receipts",
    ):
        unchanged = after[field] == before[field]
        assert unchanged, f"late receipt changed {field}"
    assert len(after["audit"]) == len(before["audit"]) + 1
    [event] = [e for e in after["events"] if e not in before["events"]]
    _safe(event)
    assert event["request_id"] == root
    async with c["service"].connection() as conn:
        audit = await (
            await conn.execute(
                "SELECT actor,action,payload FROM audit_events WHERE tenant=%s AND request_id=%s "
                "ORDER BY id DESC LIMIT 1",
                (c["tenant"], root),
            )
        ).fetchone()
    _safe(audit)
    assert (audit["actor"], audit["action"]) == ("user:security", "procurement.late_receipt")
    assert audit["payload"]["late_receipt_id"] == event["summary"]["late_receipt_id"]


async def _recorded_count(c, root):
    async with c["service"].connection() as conn:
        row = await (
            await conn.execute(
                "SELECT count(*) AS total FROM procurement_late_receipts "
                "WHERE tenant=%s AND request_id=%s",
                (c["tenant"], root),
            )
        ).fetchone()
    return row["total"]


def _rejected(response, status, detail):
    assert response.status_code == status, detail
    assert _safe(response.json())["detail"] == detail


async def test_late_receipt_rejects_unclosed_and_unmatched_evidence(procurement):
    c = procurement
    _, root, body = await _pending(c)
    _rejected(await _record(c, root), 409, "procurement_late_receipt_not_closed")
    assert await _recorded_count(c, root) == 0
    _ok(await _close(c, root))
    saved = await _closure_row(c, root)

    async def unrecorded(expected):
        before = await facts(c, root)
        detail = _safe(_ok(await _record(c, root)))
        assert detail["late_receipt_result"] == expected
        assert detail["manual_closure"]["current_delivered_seats"] == 2
        assert detail["manual_closure"]["late_receipts"] == []
        unchanged = await facts(c, root) == before
        assert unchanged, "a scan without evidence changed workflow or supplier facts"

    await unrecorded(_scan(unmatched=1))
    supplier = await _supplier_commit(c, body)
    for changes in (
        {"order_id": "not-the-original-order"},
        {"user_id": "not-the-original-identity"},
        {"active": False},
        {"delivered_at": "2026-01-01T08:01:00"},
        {"delivered_at": "not-a-time"},
        {"delivered_at": None, "unexpected_receipt_field": "not-seat-state"},
    ):
        await _receipt_response(c, body, dict(supplier, result={**supplier["result"], **changes}))
        await unrecorded(_scan(unmatched=1))
    await _receipt_response(c, body, dict(supplier, operation="money.create_order"))
    await unrecorded(_scan(unmatched=1))
    await _receipt_response(c, body, supplier)
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE mockcorp_receipts SET key=%s WHERE tenant=%s AND key=%s",
            ("unrelated-batch-key", c["tenant"], body["receipt_key"]),
        )
    await unrecorded(_scan(unmatched=1))
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE mockcorp_receipts SET key=%s WHERE tenant=%s AND key=%s",
            (body["receipt_key"], c["tenant"], "unrelated-batch-key"),
        )
        run = await (
            await conn.execute(
                "SELECT journal FROM execution_runs WHERE request_id=%s",
                (body["batch_request_id"],),
            )
        ).fetchone()
    journal = run["journal"]
    for changes in (
        {"operation": "money.create_order"},
        {"key": "forged-journal-key"},
        {"status": "failed", "outcome_unknown": False},
    ):
        steps = [
            dict(entry, **changes) if entry["step_id"] == body["step_id"] else entry
            for entry in journal["steps"]
        ]
        async with c["service"].connection() as conn:
            await conn.execute(
                "UPDATE execution_runs SET journal=%s WHERE request_id=%s",
                (Jsonb(dict(journal, steps=steps)), body["batch_request_id"]),
            )
        await unrecorded(_scan(checked=0))
    async with c["service"].connection() as conn, conn.transaction():
        await conn.execute(
            "UPDATE execution_runs SET journal=%s WHERE request_id=%s",
            (Jsonb(journal), body["batch_request_id"]),
        )
        await conn.execute(
            "UPDATE mockcorp_state SET state=jsonb_set(state,ARRAY['seats',%s,'active'],'false') "
            "WHERE tenant=%s",
            (supplier["result"]["id"], c["tenant"]),
        )
    await unrecorded(_scan(unmatched=1))
    assert await _recorded_count(c, root) == 0
    assert await _closure_row(c, root) == saved
    closure = (await _get(c, f"/v1/approval-requests/{root}"))["manual_closure"]
    assert (closure["current_delivered_seats"], closure["current_unverified_seats"]) == (2, 1)
    assert closure["late_receipts"] == []


async def test_late_receipt_deduplicates_during_contention_and_preserves_unknown_time(procurement):
    c = procurement
    _, root, body = await _pending(c)
    _ok(await _close(c, root))
    supplier = await _supplier_commit(c, body)
    await _receipt_response(
        c, body, dict(supplier, result=dict(supplier["result"], delivered_at=None))
    )
    before = await facts(c, root)
    submissions = []
    try:
        async with c["service"].connection() as conn, conn.transaction():
            await conn.execute("SELECT id FROM approval_requests WHERE id=%s FOR UPDATE", (root,))
            submissions.extend(create_task(_record(c, root)) for _ in range(2))
            await sleep(0.25)
            assert not any(task.done() for task in submissions), "busy lock must be retried"
    finally:
        responses = await wait_for(gather(*submissions), timeout=20)
    results = [_safe(_ok(response))["late_receipt_result"] for response in responses]
    assert sorted(results, key=lambda result: result["recorded"]) == [
        _scan(duplicate=1),
        _scan(recorded=1),
    ]
    assert _safe(_ok(await _record(c, root)))["late_receipt_result"] == _scan(duplicate=1)
    path = f"/v1/approval-requests/{root}"
    for _ in range(2):
        closure = _safe(await _get(c, path))["manual_closure"]
        assert (closure["current_delivered_seats"], closure["current_unverified_seats"]) == (3, 0)
        [late] = closure["late_receipts"]
        assert late["delivered_at"] is None
        assert late["received_at"] is not None
    assert await _recorded_count(c, root) == 1
    after = await facts(c, root)
    assert len(after["audit"]) == len(before["audit"]) + 1
    assert len(after["events"]) == len(before["events"]) + 1


async def test_late_receipt_rechecks_live_opa_and_redacts_hidden_batch(procurement, opa_server):
    c = procurement
    _, root, body = await _pending(c)
    _ok(await _close(c, root))
    supplier = await _supplier_commit(c, body)
    timestamp = "2026-01-01T08:01:00+08:00"
    await _receipt_response(
        c, body, dict(supplier, result=dict(supplier["result"], delivered_at=timestamp))
    )
    path = f"/v1/approval-requests/{root}"
    batch = body["batch_request_id"]
    tenant = json.dumps(c["tenant"])
    module = f"/v1/policies/t17-revoke-{uuid4().hex}"
    rule = f"""package caseflow.authz
import rego.v1
_hard_deny if {{
    input.action == "approval.resolve"
    input.user.tenant == {tenant}
    input.resource.id == {json.dumps(root)}
    input.user.id == "security"
}}
_hard_deny if {{
    input.action == "approval.read"
    input.user.tenant == {tenant}
    input.resource.id == {json.dumps(root)}
    input.user.id == "admin"
}}
"""
    async with httpx.AsyncClient(base_url=opa_server, trust_env=False) as opa:
        try:
            _ok(await opa.put(module, content=rule, headers={"Content-Type": "text/plain"}))
            _rejected(await _record(c, root), 403, "procurement_late_receipt_forbidden")
            _rejected(await _record(c, root, "admin"), 404, "approval_not_found")
            denied = _safe(await _get(c, path, "security"))
            closure = denied["manual_closure"]
            assert (closure["current_delivered_seats"], closure["expected_seats"]) == (2, 3)
            assert denied["can_check_late_receipts"] is False
        finally:
            assert (await opa.delete(module)).status_code == 200
        assert await _recorded_count(c, root) == 0
        restored = _safe(await _get(c, path, "security"))
        assert restored["can_check_late_receipts"] is True

        result = _safe(_ok(await _record(c, root)))
        assert result["late_receipt_result"] == _scan(recorded=1)
        assert result["can_check_late_receipts"] is False
        assert result["manual_closure"]["current_delivered_seats"] == 3
        [limited] = result["manual_closure"]["late_receipts"]
        assert (limited["person_id"], limited["display_name"]) == ("peer", "peer")
        assert datetime.fromisoformat(limited["delivered_at"]) == datetime.fromisoformat(timestamp)
        assert datetime.fromisoformat(limited["received_at"]) > datetime.fromisoformat(timestamp)
        [owner] = _safe(await _get(c, path))["manual_closure"]["late_receipts"]
        assert owner["display_name"] == "小陈"

        rule = f"""package caseflow.authz
import rego.v1
_hard_deny if {{
    input.action == "approval.read"
    input.user.tenant == {tenant}
    input.resource.id == {json.dumps(batch)}
    input.user.id == "security"
}}
"""
        try:
            _ok(await opa.put(module, content=rule, headers={"Content-Type": "text/plain"}))
            closure = _safe(await _get(c, path, "security"))["manual_closure"]
        finally:
            assert (await opa.delete(module)).status_code == 200
    assert closure["current_delivered_seats"] == 3
    [hidden] = closure["late_receipts"]
    assert all(
        hidden[k] is None
        for k in ("person_id", "display_name", "batch_request_id", "step_id", "seat_id")
    )
    assert not {"receipt_key", "identity_user_id", "receipt_fingerprint"} & hidden.keys()
