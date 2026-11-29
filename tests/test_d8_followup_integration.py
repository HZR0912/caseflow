"""D8 replay/security against real isolated PostgreSQL/OPA and original business services."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from apps.api.assistant import followup_model
from core.assistant.followup import Followup
from core.assistant.model import Reply
from core.assistant.service import Conversations
from core.graph import stages

from tests.test_d2_assistant_integration import BASE, ok
from tests.test_d4_procurement_integration import commit, proposal
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import decide, detail, drive, procurement, quote

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def submitted(c, *, quantity=1, people=None):
    q = ok(await quote(c, "ci-seat", quantity))
    sid, p = await proposal(
        c,
        [
            dict(
                item_id="ci-seat",
                quantity=quantity,
                assignee_ids=people if people is not None else ["emp"],
                quote=q["quote"],
            )
        ],
        5500 * quantity,
    )
    row = await commit(c, sid, p)
    return sid, row


def path(sid, rid):
    return BASE + f"/{sid}/followup/approval/{rid}"


async def read(c, sid, rid, **params):
    return await c["client"].get(path(sid, rid), headers=auth("emp"), params=params)


async def test_closed_page_approval_replay_is_current_not_cached(procurement):
    c = procurement
    sid, row = await submitted(c)
    before = ok(await read(c, sid, row["id"], limit=1))
    ok(await decide(c, row["id"], row["plan_hash"], "procurement", "lead"))
    assert await drive(c, row["id"]) == "succeeded"
    feed = ok(await read(c, sid, row["id"], cursor=before["cursor"], limit=1))
    events = []
    while True:
        events.extend(feed["events"])
        assert feed["facts"]["progress"]["state"] == "succeeded"
        if not feed["has_more"]:
            break
        feed = ok(await read(c, sid, row["id"], cursor=feed["cursor"], limit=1))
    assert events and len({e["id"] for e in events}) == len(events)
    assert [e["sequence"] for e in events] == sorted(e["sequence"] for e in events)
    empty = ok(await read(c, sid, row["id"], cursor=feed["cursor"]))
    assert empty["events"] == []
    assert empty["facts"]["business"] == (await detail(c, row["id"]))["business"]
    assert len(c["store"].snapshot(c["tenant"])["orders"]) == 1


async def test_duplicate_same_time_and_late_events_never_roll_back_state(procurement):
    c = procurement
    sid, row = await submitted(c)
    ok(await decide(c, row["id"], row["plan_hash"], "procurement", "lead"))
    assert await drive(c, row["id"]) == "succeeded"
    first = ok(await read(c, sid, row["id"]))
    async with c["service"].connection() as conn, conn.transaction():
        raw = await c["service"].row(
            conn, row["id"], c["service"].current_subject("emp", c["tenant"])
        )
        for key in ("d8_same_1", "d8_same_2", "d8_same_1"):
            await stages.event(conn, raw, key, "awaiting_approval")
    page = ok(await read(c, sid, row["id"], cursor=first["cursor"]))
    assert len(page["events"]) == 2
    assert page["events"][0]["occurred_at"] == page["events"][1]["occurred_at"]
    assert page["events"][0]["sequence"] < page["events"][1]["sequence"]
    assert page["facts"]["progress"]["state"] == "succeeded"
    assert page["fact_version"] == first["fact_version"]
    # Request replay/out-of-order responses contain the same current projection.
    again = ok(await read(c, sid, row["id"], cursor=first["cursor"]))
    assert again["events"] == page["events"] and again["fact_version"] == page["fact_version"]
    assert not ok(await read(c, sid, row["id"], cursor=page["cursor"]))["events"]


async def test_cursor_is_session_object_scope_bound_and_invalid_requires_resync(procurement):
    c = procurement
    sid, row = await submitted(c)
    feed = ok(await read(c, sid, row["id"]))
    other_sid, other = await submitted(c)
    assert (await read(c, other_sid, other["id"], cursor=feed["cursor"])).status_code == 409
    assert (await read(c, sid, row["id"], cursor="invalid")).json()[
        "detail"
    ] == "assistant_followup_resync_required"
    denied = await c["client"].get(path(sid, row["id"]), headers=auth("lead"))
    assert denied.status_code == 404
    current = c["service"].current_subject("emp", c["tenant"])
    service = Followup(Conversations(c["service"]))
    _, _, scope = await service.facts(current, sid, "approval", row["id"])
    expired = service.token(
        current,
        sid,
        dict(
            purpose="followup_cursor_v1",
            scope=scope,
            kind="approval",
            rid=row["id"],
            after=0,
            anchor=None,
            expires=(datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
        ),
    )
    assert (await read(c, sid, row["id"], cursor=expired)).status_code == 409


async def test_expiry_invalidates_card_before_worker_scan(procurement):
    c = procurement
    sid, row = await submitted(c)
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE approval_requests SET expires_at=now()+interval '2 seconds' WHERE id=%s",
            (row["id"],),
        )
    before = ok(await read(c, sid, row["id"]))
    card = before["actions"][0]
    await asyncio.sleep(2.2)
    # No worker/job invocation: wall-clock expiry must already invalidate an old card.
    response = await c["client"].post(
        path(sid, row["id"]) + "/actions/" + card["id"],
        headers=auth("emp"),
        json={"token": card["token"]},
    )
    assert response.status_code == 409, response.text
    assert ok(await read(c, sid, row["id"]))["facts"]["progress"]["state"] == "expired"
    assert not c["store"].snapshot(c["tenant"])["orders"]


@pytest.mark.parametrize(
    "change", ["cancel", "expire", "delete", "session_expire", "revoke", "scope"]
)
async def test_stale_cards_private_events_and_explanations_are_rejected(procurement, change):
    c = procurement
    sid, row = await submitted(c)
    before = ok(await read(c, sid, row["id"]))
    card = before["actions"][0]
    if change == "cancel":
        ok(await c["client"].post(f"/v1/approval-requests/{row['id']}/cancel", headers=auth("emp")))
    elif change in {"expire", "session_expire"}:
        table = "approval_requests" if change == "expire" else "memory_sessions"
        async with c["service"].connection() as conn:
            await conn.execute(
                f"UPDATE {table} SET expires_at=now()-interval '1 second' WHERE id=%s",
                (row["id"] if change == "expire" else sid,),
            )
        if change == "expire":
            await c["jobs"].run(row["id"])
    elif change == "delete":
        ok(await c["client"].delete(BASE + "/" + sid, headers=auth("emp")))
    elif change == "revoke":
        current = c["holder"][0]
        c["holder"][0] = current.model_copy(
            update={
                "auth_credentials": [
                    i.model_copy(update={"roles": ["intern"]}) if i.user_id == "emp" else i
                    for i in current.auth_credentials
                ]
            }
        )
    else:
        async with c["service"].connection() as conn:
            await conn.execute(
                "UPDATE org_versions SET version=version+1 WHERE tenant=%s", (c["tenant"],)
            )
    denied = await c["client"].post(
        path(sid, row["id"]) + "/actions/" + card["id"],
        headers=auth("emp"),
        json={"token": card["token"]},
    )
    assert denied.status_code in {403, 409, 410}, denied.text
    if change not in {"cancel", "expire"}:
        assert (await read(c, sid, row["id"], cursor=before["cursor"])).status_code in {403, 410}
    else:
        assert ok(await read(c, sid, row["id"]))["facts"]["status"] in {"cancelled", "expired"}
    reviewer = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("lead"))
    assert reviewer.status_code == 200
    assert not c["store"].snapshot(c["tenant"])["orders"]


class ExplanationDouble:
    paid = False
    mode = "test_model"
    name = model = "explicit_followup_double"

    def __init__(self, wait=None):
        self.calls, self.wait = 0, wait

    def readiness(self):
        return None

    async def complete(self, context):
        self.calls += 1
        if self.wait:
            await self.wait()
        f = context["facts"]
        d = f["business"].get("delivery") or {}
        delivered = d.get("delivered_seats")
        assert context["verified_counts"] == dict(
            delivered_seats=delivered,
            remaining_seats=d["expected_seats"] - delivered if delivered is not None else None,
        )
        return Reply(
            json.dumps(
                dict(
                    schema_version=1,
                    state=f["progress"]["state"],
                    fact_version=context["fact_version"],
                    message="按当前事实进入原办理流程核对。",
                    next_action=f["allowed_actions"][-1]["id"],
                    delivered_seats=delivered,
                    remaining_seats=d["expected_seats"] - delivered
                    if delivered is not None
                    else None,
                    evidence=["progress"],
                )
            ),
            100,
            100,
            "stop",
            400,
        )


async def test_explanation_is_idempotent_and_not_required_by_worker(procurement):
    c = procurement
    sid, row = await submitted(c)
    double = ExplanationDouble()
    c["api"].dependency_overrides[followup_model] = lambda: double
    feed = ok(await read(c, sid, row["id"]))
    key = str(uuid4())

    async def explain():
        return await c["client"].post(
            path(sid, row["id"]) + "/explanations",
            headers={**auth("emp"), "Idempotency-Key": key},
            json={"fact_version": feed["fact_version"]},
        )

    first = ok(await explain())
    assert first["mode"] == "test_model"
    assert ok(await explain()) == first and double.calls == 1
    c["api"].dependency_overrides.pop(followup_model)
    disabled = ok(
        await c["client"].post(
            path(sid, row["id"]) + "/explanations",
            headers={**auth("emp"), "Idempotency-Key": str(uuid4())},
            json={"fact_version": feed["fact_version"]},
        )
    )
    assert disabled["mode"] == "unavailable" and disabled["usage"]["model_calls"] == 0
    ok(await decide(c, row["id"], row["plan_hash"], "procurement", "lead"))
    assert await drive(c, row["id"]) == "succeeded"


@pytest.mark.parametrize("change", ["business", "scope", "delete"])
async def test_late_model_response_cannot_publish_after_change(procurement, change):
    c = procurement
    sid, row = await submitted(c)
    started, release = asyncio.Event(), asyncio.Event()

    async def wait():
        started.set()
        await release.wait()

    c["api"].dependency_overrides[followup_model] = lambda: ExplanationDouble(wait)
    feed = ok(await read(c, sid, row["id"]))
    task = asyncio.create_task(
        c["client"].post(
            path(sid, row["id"]) + "/explanations",
            headers={**auth("emp"), "Idempotency-Key": str(uuid4())},
            json={"fact_version": feed["fact_version"]},
        )
    )
    await asyncio.wait_for(started.wait(), 10)
    if change == "business":
        ok(await decide(c, row["id"], row["plan_hash"], "procurement", "lead"))
    elif change == "delete":
        ok(await c["client"].delete(BASE + "/" + sid, headers=auth("emp")))
    else:
        async with c["service"].connection() as conn:
            await conn.execute(
                "UPDATE org_versions SET version=version+1 WHERE tenant=%s", (c["tenant"],)
            )
    release.set()
    response = await task
    assert response.status_code in {403, 409, 410}, response.text
    assert "按当前事实" not in response.text


@pytest.mark.parametrize(
    "invalid", ["length", "action", "state", "quantity", "null_remaining", "claim", "failure"]
)
async def test_invalid_or_failed_explanation_never_becomes_business_fact(procurement, invalid):
    c = procurement
    sid, row = await submitted(c)

    class InvalidExplanation(ExplanationDouble):
        async def complete(self, context):
            if invalid == "failure":
                self.calls += 1
                raise TimeoutError()
            reply = await super().complete(context)
            if invalid == "length":
                reply.finish_reason = "length"
                return reply
            data = json.loads(reply.content)
            data.update(
                {
                    "action": {"next_action": "refund"},
                    "state": {"state": "succeeded"},
                    "quantity": {"delivered_seats": 9},
                    "null_remaining": {"remaining_seats": None},
                    "claim": {"message": "已通知管理员并已转人工。"},
                }[invalid]
            )
            reply.content = json.dumps(data)
            return reply

    model = InvalidExplanation()
    c["api"].dependency_overrides[followup_model] = lambda: model
    feed = ok(await read(c, sid, row["id"]))
    key = str(uuid4())
    for _ in range(2):
        result = ok(
            await c["client"].post(
                path(sid, row["id"]) + "/explanations",
                headers={**auth("emp"), "Idempotency-Key": key},
                json={"fact_version": feed["fact_version"]},
            )
        )
        assert result["mode"] == "unavailable" and "decision" not in result
    assert model.calls == 1
    assert ok(await read(c, sid, row["id"]))["fact_version"] == feed["fact_version"]
    assert not c["store"].snapshot(c["tenant"])["orders"]
