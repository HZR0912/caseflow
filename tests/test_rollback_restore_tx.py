"""Procurement restore protocol against real PostgreSQL, OPA and ASGI routes."""

import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from core.assistant import draft_history, restore_rules
from core.assistant.runs import Runs
from core.assistant.service import Conversations
from core.errors import ApprovalError
from core.graph.approval_service import ApprovalService
from core.policy.opa_client import PolicySubject

from tests.test_d2_assistant_integration import BASE, commit, confirm, ok, plan, post
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement, quote
from tests.test_procurement_workspace_drafts_integration import start_workspace

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def view(c, sid):
    return ok(await c["client"].get(f"{BASE}/{sid}", headers=auth("emp")))


async def restore(c, sid, version, target=None, *, key=None, who="emp"):
    return await post(
        c,
        f"/{sid}/procurement-draft/restore",
        {"expected_version": version, "target": target or {"initial": True}},
        who,
        key,
    )


async def save_workspace(c, path, before, purpose):
    return await c["client"].put(
        path,
        headers=auth("emp"),
        json={
            "expected_version": before["version"],
            "draft": {**before["draft"], "purpose": purpose},
        },
    )


def error(response, status, detail):
    assert response.status_code == status, response.text
    assert response.json()["detail"] == detail


async def race(monkeypatch, sid, event_kind, winner, *losers):
    """Hold the winner after its write, with every waiter at that session's lock."""
    original_event = Conversations.event
    original_lock = ApprovalService.locked_session
    written, release = asyncio.Event(), asyncio.Event()
    reached = [asyncio.Event() for _ in losers]
    pids = {}

    async def event(self, conn, target, kind, data):
        cursor = await original_event(self, conn, target, kind, data)
        if target == sid and kind == event_kind and asyncio.current_task().get_name() == "winner":
            pids["winner"] = conn.info.backend_pid
            written.set()
            await asyncio.wait_for(release.wait(), 20)
        return cursor

    @asynccontextmanager
    async def locked(self, conn, lock_id, **kwargs):
        name = asyncio.current_task().get_name()
        if lock_id == "assistant:" + sid and name.startswith("loser-"):
            pids[name] = conn.info.backend_pid
            reached[int(name.removeprefix("loser-"))].set()
        async with original_lock(self, conn, lock_id, **kwargs) as session:
            yield session

    with monkeypatch.context() as patch:
        patch.setattr(Conversations, "event", event)
        patch.setattr(ApprovalService, "locked_session", locked)
        async with asyncio.TaskGroup() as group:
            first = group.create_task(winner(), name="winner")
            try:
                await asyncio.wait_for(written.wait(), 20)
                waiting = [
                    group.create_task(loser(), name=f"loser-{i}") for i, loser in enumerate(losers)
                ]
                for ready in reached:
                    await asyncio.wait_for(ready.wait(), 20)
                assert len(set(pids.values())) == len(losers) + 1
                assert not any(task.done() for task in waiting)
            finally:
                release.set()
        return first.result(), [task.result() for task in waiting]


@pytest.mark.parametrize("restore_wins", [False, True])
async def test_workspace_put_and_restore_serialize(procurement, monkeypatch, restore_wins):
    c = procurement
    sid, path = await start_workspace(c)
    before = ok(await c["client"].get(path, headers=auth("emp")))

    async def reset():
        return await restore(c, sid, before["version"])

    async def put():
        return await save_workspace(c, path, before, "deployment")

    kind = draft_history.RESTORED if restore_wins else "procurement_workspace_saved"
    winner, [loser] = await race(
        monkeypatch, sid, kind, *((reset, put) if restore_wins else (put, reset))
    )
    assert ok(winner)["version"] == before["version"] + 1
    error(loser, 409, "assistant_version_conflict_reload_required")
    assert loser.json()["current_version"] == before["version"] + 1
    active = await view(c, sid)
    assert len(active["turns"]) == 2
    assert active["active_since_version"] == (active["version"] if restore_wins else 0)
    assert active["requirement_state"].get("purpose") == (None if restore_wins else "deployment")


async def test_d2_submission_without_version_bump_fences_first_draft_writes(
    procurement, monkeypatch
):
    c = procurement
    sid = ok(await post(c, "", {"business_type": "procurement"}))["id"]
    q = ok(await quote(c, "ci-seat", 1))
    request = {
        "lines": [{"item_id": "ci-seat", "quantity": 1, "quote": q["quote"]}],
        "purpose": "tooling",
        "text": "procurement",
        "expected_total_cents": q["total_cents"],
    }
    confirmation = await confirm(c, sid, await plan(c, sid, request))
    version = (await view(c, sid))["version"]
    first, [rejected] = await race(
        monkeypatch,
        sid,
        "submitted",
        lambda: commit(c, sid, confirmation),
        lambda: restore(c, sid, version),
    )
    assert ok(first)["request_ref"]["kind"] == "approval"
    error(rejected, 409, draft_history.FIRST_REQUIRED)
    after = await view(c, sid)
    assert after["version"] == version and len(after["submissions"]) == 1
    assert after["active_since_version"] == 0 and after["restore_targets"] == []


@pytest.mark.parametrize("operation", ["prepare", "propose", "turn"])
async def test_stale_first_draft_read_rechecked_under_submission_lock(
    procurement, monkeypatch, operation
):
    c = procurement
    sid = ok(await post(c, "", {"business_type": "procurement"}))["id"]
    q = ok(await quote(c, "ci-seat", 1))
    request = {
        "lines": [{"item_id": "ci-seat", "quantity": 1, "quote": q["quote"]}],
        "purpose": "tooling",
        "text": "procurement",
        "expected_total_cents": q["total_cents"],
    }
    confirmation = await confirm(c, sid, await plan(c, sid, request))
    version = (await view(c, sid))["version"]
    operations = {
        "prepare": ("procurement-prepare", {"quote": False}),
        "propose": ("proposals", {"proposal_key": str(uuid4()), "request": request}),
        "turn": ("turns", {"turn_key": str(uuid4()), "content": "请问申请现在的进度？"}),
    }
    endpoint, body = operations[operation]
    first, [response] = await race(
        monkeypatch,
        sid,
        "submitted",
        lambda: commit(c, sid, confirmation),
        lambda: post(c, f"/{sid}/{endpoint}", {"expected_version": version, **body}),
    )
    ok(first)
    if operation == "turn":
        parsed = ok(response)
        assert parsed["procurement_reply"] and parsed["requirement_state"] == {}
    else:
        error(
            response,
            409,
            draft_history.FIRST_REQUIRED
            if operation == "prepare"
            else "assistant_submitted_procurement_requires_successor",
        )
        assert (await view(c, sid))["version"] == version


async def test_receipt_cross_actions_revocation_and_atomic_failure(procurement, monkeypatch):
    c = procurement
    sid, path = await start_workspace(c)
    initial = await view(c, sid)
    first = initial["turns"][0]["turn_key"]
    before = ok(await c["client"].get(path, headers=auth("emp")))
    edited = ok(await save_workspace(c, path, before, "deployment"))
    assert (await view(c, sid))["undo_restore_target"] == {"turn_key": first}
    version, key = edited["version"], str(uuid4())
    target = {"turn_key": first}
    error(await restore(c, sid, version, key=first), 409, "assistant_operation_key_conflict")
    error(
        await restore(c, sid, version, target, who="peer"), 404, "assistant_conversation_not_found"
    )
    error(
        await restore(c, sid, version, {"turn_key": str(uuid4())}),
        404,
        "assistant_restore_target_not_found",
    )
    original = Conversations.event

    async def fail_after_event(self, conn, event_sid, kind, data):
        cursor = await original(self, conn, event_sid, kind, data)
        if kind == draft_history.RESTORED:
            raise ApprovalError(503, "injected_after_restore_event")
        return cursor

    saved_before = await view(c, sid)
    store_before = c["store"].snapshot(c["tenant"])
    with monkeypatch.context() as patch:
        patch.setattr(Conversations, "event", fail_after_event)
        error(await restore(c, sid, version, target, key=key), 503, "injected_after_restore_event")
    saved_after = await view(c, sid)
    assert saved_after == saved_before
    result = ok(await restore(c, sid, version, target, key=key))
    assert result == {
        "turn_key": key,
        "version": version + 1,
        "current_revision": None,
        "event_cursor": saved_before["event_cursor"] + 1,
        "replayed": False,
    }
    restored = await view(c, sid)
    assert restored["requirement_state"]["purpose"] == initial["requirement_state"]["purpose"]
    assert restored["active_turns"] == restored["turns"][-1:]
    assert restored["undo_restore_target"] is None
    current = ok(await c["client"].get(path, headers=auth("emp")))
    ok(await save_workspace(c, path, current, "release tooling"))
    assert ok(await restore(c, sid, version, target, key=key)) == {**result, "replayed": True}
    error(
        await restore(c, sid, version + 1, target, key=key), 409, "assistant_operation_key_conflict"
    )
    error(
        await post(
            c,
            f"/{sid}/turns",
            {"turn_key": key, "expected_version": version + 2, "content": "hello"},
        ),
        409,
        "assistant_operation_key_conflict",
    )
    assert c["store"].snapshot(c["tenant"]) == store_before
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE org_versions SET version=version+1 WHERE tenant=%s", (c["tenant"],)
        )
    error(
        await restore(c, sid, version, target, key=key),
        403,
        "assistant_history_scope_changed_start_new_conversation",
    )
    async with c["service"].connection() as conn:
        await conn.execute("UPDATE memory_sessions SET expires_at=now() WHERE id=%s", (sid,))
    error(await restore(c, sid, version, target, key=key), 410, "assistant_conversation_gone")
    # Exercise regular erasure and leave no expired session for the global cleanup tests.
    error(
        await c["client"].get(f"{BASE}/{sid}", headers=auth("emp")),
        410,
        "assistant_conversation_gone",
    )


async def test_strict_restore_and_directory_failure(procurement, monkeypatch):
    c = procurement
    sid, _ = await start_workspace(c)
    before = await view(c, sid)
    endpoint = f"/{sid}/procurement-draft/restore"
    valid = {"expected_version": before["version"], "target": {"initial": True}}
    for invalid in (
        {**valid, "expected_version": True},
        {**valid, "expected_version": "1"},
        {**valid, "target": {"initial": 1}},
        {**valid, "target": {"initial": False}},
        {**valid, "target": {"initial": True, "turn_key": str(uuid4())}},
        {**valid, "quote": "untrusted"},
        {**valid, "snapshot": {}},
        {**valid, "target": {"initial": True, "budget_cents": 900}},
    ):
        assert (await post(c, endpoint, invalid)).status_code == 422
    assert (await post(c, endpoint, valid, key="invalid")).status_code == 422
    assert (
        await c["client"].post(BASE + endpoint, json=valid, headers=auth("emp"))
    ).status_code == 422

    async def unavailable(*_):
        raise ApprovalError(503, "assistant_procurement_directory_unavailable")

    monkeypatch.setattr(restore_rules, "current_roster", unavailable)
    error(
        await restore(c, sid, before["version"]), 503, "assistant_procurement_directory_unavailable"
    )
    assert await view(c, sid) == before


async def test_restore_clears_confirmation_budget_and_late_run(procurement):
    c = procurement
    sid = ok(await post(c, "", {"business_type": "procurement"}))["id"]
    turn = ok(
        await post(
            c, f"/{sid}/turns", {"turn_key": str(uuid4()), "expected_version": 0, "content": "你好"}
        )
    )
    q = ok(await quote(c, "ci-seat", 1))
    request = {
        "lines": [{"item_id": "ci-seat", "quantity": 1, "quote": q["quote"]}],
        "purpose": "tooling",
        "text": "procurement",
        "expected_total_cents": q["total_cents"],
    }
    confirmation = await confirm(c, sid, await plan(c, sid, request, version=turn["version"]))
    svc = Conversations(c["service"])
    subject = c["subjects"]["emp"]
    version = (await view(c, sid))["version"]
    async with c["service"].connection() as conn, conn.transaction():
        await conn.execute(
            "INSERT INTO assistant_runs(session_id,turn_key,source_version,input_hash,status,mode,"
            "lease_until) VALUES(%s,%s,%s,'fixture','running','structured',"
            "now()+interval '1 hour')",
            (sid, turn["turn_key"], turn["version"]),
        )
        await conn.execute(
            "UPDATE memory_sessions SET procurement_budget_summary=%s WHERE id=%s",
            (svc.seal(subject, sid, {"version": version, "summary": {}}), sid),
        )
    error(
        await restore(c, sid, version, {"turn_key": turn["turn_key"]}),
        409,
        "assistant_restore_snapshot_unavailable",
    )
    receipt = ok(await restore(c, sid, version))
    assert (await commit(c, sid, confirmation)).status_code == 409
    await Runs(svc, None, None, None).finish(
        subject,
        sid,
        turn["turn_key"],
        {
            "decision": {"candidate": "old suggestion"},
            "observations": [],
        },
        "completed",
        "structured",
    )
    run = ok(await c["client"].get(f"{BASE}/{sid}/runs/{turn['turn_key']}", headers=auth("emp")))
    assert run["status"] == "stale" and run["result"] is None
    options = ok(await c["client"].get(f"{BASE}/{sid}/procurement-options", headers=auth("emp")))
    assert options["version"] == receipt["version"] and options["stock_plan"] is None
    after = await view(c, sid)
    assert after["latest_run"]["status"] == "stale"
    assert not after["submissions"] and after["current_revision"] is None
    assert after["active_since_version"] == receipt["version"]
    async with c["service"].connection() as conn:
        row = await (
            await conn.execute(
                "SELECT procurement_budget_summary FROM memory_sessions WHERE id=%s", (sid,)
            )
        ).fetchone()
        assert row["procurement_budget_summary"] is None


async def test_branch_survives_display_window_and_old_targets_are_addressable(procurement):
    c = procurement
    sid, _ = await start_workspace(c)
    before = await view(c, sid)
    target = {"turn_key": before["turns"][0]["turn_key"]}
    reset = ok(await restore(c, sid, before["version"]))
    # Add real sealed no-op turns in one transaction to avoid 51 redundant HTTP/OPA calls.
    async with c["service"].connection() as conn, conn.transaction():
        svc = Conversations(c["service"])
        version = reset["version"]
        row = await (
            await conn.execute(
                "SELECT content FROM assistant_turns WHERE session_id=%s AND version=%s",
                (sid, version),
            )
        ).fetchone()
        identity = next(
            i
            for i in c["service"].approver_candidates()
            if i["id"] == "emp" and i["tenant"] == c["tenant"]
        )
        subject = PolicySubject.model_validate(identity)
        state = svc.open(subject, sid, row["content"])["requirement_state"]
        for _ in range(51):
            version += 1
            await conn.execute(
                "INSERT INTO assistant_turns(session_id,turn_key,input_hash,version,content) "
                "VALUES(%s,%s,%s,%s,%s)",
                (
                    sid,
                    str(uuid4()),
                    "no-op",
                    version,
                    svc.seal(
                        subject, sid, {"content": "hello", "facts": {}, "requirement_state": state}
                    ),
                ),
            )
        await conn.execute("UPDATE memory_sessions SET version=%s WHERE id=%s", (version, sid))
    bounded = await view(c, sid)
    assert bounded["active_since_version"] == reset["version"]
    assert bounded["active_turns"] == bounded["turns"] and len(bounded["turns"]) == 50
    assert bounded["undo_restore_target"] is None
    assert target not in [t["target"] for t in bounded["restore_targets"]]
    again = ok(await restore(c, sid, bounded["version"], target))
    assert again["version"] == bounded["version"] + 1
    current = await view(c, sid)
    assert current["requirement_state"]["purpose"] == before["requirement_state"]["purpose"]
    assert current["active_since_version"] == again["version"]
