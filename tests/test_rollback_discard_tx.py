"""P2 conversation tombstones and the shared original procurement lock."""

import asyncio
import json
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from core.assistant import successor_discard
from core.assistant.service import Conversations
from core.graph.approval_service import ApprovalService
from core.procurement import operations

from tests.test_d2_assistant_integration import BASE, commit, confirm, new, ok, plan, post
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_operations_integration import replacement_body
from tests.test_p7_procurement_integration import detail, procurement
from tests.test_t12_revision_integration import employee_turn, submitted_workspace

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def view(c, sid):
    return ok(await c["client"].get(f"{BASE}/{sid}", headers=auth("emp")))


async def discard(c, sid, version, turn, *, key=None, who="emp"):
    return await post(
        c,
        f"/{sid}/procurement-successor-draft/discard",
        {
            "expected_version": version,
            "draft_turn_key": turn,
        },
        who,
        key,
    )


def expect(response, code, detail):
    assert response.status_code == code, response.text
    assert response.json()["detail"] == detail


async def save_legacy(c, sid, version, draft):
    return await post(
        c,
        f"/{sid}/turns",
        {
            "expected_version": version,
            "turn_key": str(uuid4()),
            "content": "已明确采购使用人、商品与数量，准备新方案",
            "facts": {"procurement_draft": json.dumps(draft, ensure_ascii=False)},
        },
    )


@pytest.mark.parametrize("discard_first", [False, True])
async def test_original_revision_and_discard_serialize(procurement, monkeypatch, discard_first):
    c = procurement
    sid, parent = await submitted_workspace(c)
    draft = await employee_turn(c, sid, "改成 4 席")
    before = await view(c, sid)
    body = await replacement_body(c)
    written, release, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()
    pids = {}
    actual_record, actual_event = operations.record, Conversations.event
    actual_lock, actual_source = ApprovalService.locked_session, successor_discard.check_source

    async def hold(conn):
        pids["winner"] = conn.info.backend_pid
        written.set()
        await asyncio.wait_for(release.wait(), 20)

    async def record(conn, *args, **kwargs):
        await actual_record(conn, *args, **kwargs)
        if not discard_first:
            await hold(conn)

    async def event(self, conn, session_id, kind, data):
        result = await actual_event(self, conn, session_id, kind, data)
        if discard_first and session_id == sid and kind == successor_discard.DISCARDED:
            await hold(conn)
        return result

    @asynccontextmanager
    async def locked(self, conn, lock_id, **kwargs):
        async with actual_lock(self, conn, lock_id, **kwargs) as result:
            if discard_first and lock_id == parent:
                pids["loser"] = conn.info.backend_pid
                waiting.set()
            yield result

    async def source(conn, *args, **kwargs):
        if not discard_first and kwargs.get("lock"):
            pids["loser"] = conn.info.backend_pid
            waiting.set()
        return await actual_source(conn, *args, **kwargs)

    monkeypatch.setattr(operations, "record", record)
    monkeypatch.setattr(Conversations, "event", event)
    monkeypatch.setattr(ApprovalService, "locked_session", locked)
    monkeypatch.setattr(successor_discard, "check_source", source)

    async def original():
        return await c["client"].post(
            f"/v1/procurement/requests/{parent}/revise",
            json=body,
            headers={**auth("emp"), "Idempotency-Key": str(uuid4())},
        )

    async def tombstone():
        return await discard(c, sid, before["version"], draft["turn_key"])

    first, second = (tombstone, original) if discard_first else (original, tombstone)
    async with asyncio.TaskGroup() as group:
        winner = group.create_task(first())
        try:
            await asyncio.wait_for(written.wait(), 20)
            loser = group.create_task(second())
            await asyncio.wait_for(waiting.wait(), 20)
            assert pids["winner"] != pids["loser"]
            async with c["service"].connection() as conn, asyncio.timeout(10):
                while True:
                    check = await (
                        await conn.execute(
                            "SELECT pg_blocking_pids(%s) AS blockers", (pids["loser"],)
                        )
                    ).fetchone()
                    if pids["winner"] in check["blockers"]:
                        break
                    await asyncio.sleep(0.025)
        finally:
            release.set()
    if discard_first:
        assert ok(winner.result())["version"] == before["version"] + 1
        assert loser.result().is_success, loser.result().text
        assert (await view(c, sid))["active_successor"] is None
    else:
        assert winner.result().is_success, winner.result().text
        expect(loser.result(), 409, "assistant_successor_already_submitted")
        assert loser.result().json()["request_ref"] == {
            "kind": "approval",
            "id": winner.result().json()["id"],
        }
        assert (await view(c, sid))["version"] == before["version"]


async def test_tombstone_clears_activity_but_not_history_or_receipts(procurement):
    c = procurement
    sid, parent = await submitted_workspace(c)
    turn = await employee_turn(c, sid, "改成 4 席")
    first = await view(c, sid)
    token = turn["revision_draft"]["payment_proof"]
    assert first["active_successor"]["draft_turn_key"] == turn["turn_key"]
    draft = {
        "revision_of": parent,
        "payment_proof": token,
        "purpose": "研发",
        "lines": [
            {"item_id": "ci-seat", "quantity": 4, "assignee_ids": []},
        ],
    }
    saved = ok(await save_legacy(c, sid, first["version"], draft))
    followup = await employee_turn(c, sid, "请问申请进度？")
    before = await view(c, sid)
    assert before["active_successor"]["draft_turn_key"] == saved["turn_key"]
    assert followup["turn_key"] != saved["turn_key"]
    request = {**await replacement_body(c), "revision_of": parent, "payment_proof": token}
    proposal = await plan(c, sid, request, version=before["version"])
    confirmation = await confirm(c, sid, proposal)
    before = await view(c, sid)
    assert before["active_successor"]["proposal_revision"] == proposal["revision"]
    key = str(uuid4())
    expect(
        await discard(c, sid, before["version"], saved["turn_key"], who="peer"),
        404,
        "assistant_conversation_not_found",
    )
    result = ok(await discard(c, sid, before["version"], saved["turn_key"], key=key))
    cleared = await view(c, sid)
    assert cleared["current_revision"] is None and cleared["active_successor"] is None
    assert cleared["successor_discarded_since_version"] == result["version"]
    assert cleared["active_turns"] == cleared["turns"][-1:]
    assert cleared["submissions"] == before["submissions"]
    assert cleared["turns"][len(first["turns"]) - 1]["revision_draft"]["payment_proof"] == token
    assert not cleared["requirement_state"].get("draft", {}).get("payment_proof")
    expect(await commit(c, sid, confirmation), 409, "assistant_proposal_stale_or_expired")
    expect(await save_legacy(c, sid, cleared["version"], draft), 409, successor_discard.CHANGED)
    expect(
        await post(
            c,
            f"/{sid}/proposals",
            {
                "proposal_key": str(uuid4()),
                "expected_version": cleared["version"],
                "request": request,
            },
        ),
        409,
        successor_discard.CHANGED,
    )
    restarted = await employee_turn(c, sid, "改成 3 席")
    assert (await view(c, sid))["active_successor"]["draft_turn_key"] == restarted["turn_key"]
    assert ok(await discard(c, sid, before["version"], saved["turn_key"], key=key)) == {
        **result,
        "replayed": True,
    }
    expect(
        await discard(c, sid, before["version"], restarted["turn_key"], key=key),
        409,
        "assistant_operation_key_conflict",
    )


async def test_discard_preserves_exact_bound_correction(procurement):
    c = procurement
    body = await replacement_body(c)
    sid = await new(c, "procurement")
    original = ok(
        await c["client"].post(
            "/v1/procurement/requests",
            json={**body, "assignee_ids": ["emp"]},
            headers={**auth("emp"), "Idempotency-Key": str(uuid4())},
        )
    )
    parent = original["id"]
    # Bind the V2 original just as the workspace submit path does.
    async with c["service"].connection() as conn:
        await conn.execute(
            "INSERT INTO assistant_submissions(session_id,business_key,confirmation_id,"
            "proposal_digest,request_kind,request_id) VALUES(%s,%s,%s,%s,'approval',%s)",
            (sid, uuid4(), uuid4(), original["plan_hash"], parent),
        )
    turn = await employee_turn(c, sid, "改成 4 席")
    correction = ok(
        await c["client"].post(
            f"/v1/approval-requests/{parent}/return-for-correction",
            headers=auth("lead"),
            json={
                "operation_key": str(uuid4()),
                "source_version": original["plan_hash"],
                "gate_id": "procurement",
                "reason": "确认用途",
                "fields": ["purpose"],
            },
        )
    )["correction"]["id"]
    before = await view(c, sid)
    assert before["active_successor"]["correction_id"] is None
    request = {**await replacement_body(c), "revision_of": parent}
    base = f"/{sid}/proposals"
    proposal = ok(
        await post(
            c,
            base,
            {
                "expected_version": before["version"],
                "proposal_key": str(uuid4()),
                "correction_id": correction,
                "request": request,
            },
        )
    )
    active = await view(c, sid)
    assert active["active_successor"]["correction_id"] == correction
    saved = ok(
        await save_legacy(
            c,
            sid,
            proposal["version"],
            {
                "revision_of": parent,
                "payment_proof": turn["revision_draft"]["payment_proof"],
                "purpose": "确认使用范围",
                "lines": [{"item_id": "ci-seat", "quantity": 4, "assignee_ids": []}],
            },
        )
    )
    edited = await view(c, sid)
    assert edited["active_successor"]["draft_turn_key"] == saved["turn_key"]
    assert edited["active_successor"]["correction_id"] == correction
    receipt = ok(await discard(c, sid, edited["version"], saved["turn_key"]))
    assert receipt["current_revision"] is None
    after = await detail(c, parent)
    assert any(
        entry["id"] == correction and entry["result_id"] is None for entry in after["corrections"]
    )
    response = await c["client"].post(
        f"/v1/procurement/requests/{parent}/revise",
        json=await replacement_body(c),
        headers={**auth("emp"), "Correction-Id": correction, "Idempotency-Key": str(uuid4())},
    )
    assert response.is_success, response.text
    reread = await detail(c, parent)
    assert any(
        entry["id"] == correction and entry["result_id"] == response.json()["id"]
        for entry in reread["corrections"]
    )


async def test_separate_intent_and_client_source_are_not_discardable(procurement):
    c = procurement
    sid, parent = await submitted_workspace(c)
    separate = await employee_turn(c, sid, "另外申请 1 席")
    assert separate["separate_demand"]
    current = await view(c, sid)
    expect(
        await discard(c, sid, current["version"], separate["turn_key"]),
        409,
        successor_discard.NOT_DISCARDABLE,
    )
    path = f"/{sid}/procurement-successor-draft/discard"
    valid = {"expected_version": current["version"], "draft_turn_key": separate["turn_key"]}
    assert (await post(c, path, {**valid, "source_request_id": parent})).status_code == 422
    assert (
        await post(c, path, {**valid, "expected_version": str(current["version"])})
    ).status_code == 422
    assert (await post(c, path, valid, key="not-a-uuid")).status_code == 422
