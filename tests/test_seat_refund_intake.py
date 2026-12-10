"""Seat refund conversation intake, using the actual supplier and approval gates."""

from uuid import uuid4

import pytest
from core.errors import ApprovalError
from core.tools.grant import CallAuthorizer
from core.tools.mcp_gateway import McpToolGateway
from psycopg.pq import TransactionStatus

from tests.test_aftercare_asset_contract import paid_seat
from tests.test_aftercare_rebind_intake import aftercare, attach, discover  # noqa: F401
from tests.test_d2_assistant_integration import new
from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401
from tests.test_p7_completion_integration import post, purchased_unassigned
from tests.test_p7_procurement_integration import decide, drive
from tests.test_p7_procurement_integration import procurement as procurement
from tests.test_t14_paid_allocation_integration import batch_body, deliver_batch, paid_stock
from tests.test_t15_allocation_unknown_verification_integration import (
    interrupted_worker,
    submit_reuse,
)

pytestmark = pytest.mark.integration


async def source(c, request, order, *, who="emp", **choice):
    sid = await new(c, "procurement", who)
    await attach(c, sid, request["id"])
    path = f"/v1/assistant/conversations/{sid}/seat-refunds"
    form = {
        "request_id": request["id"],
        "order_id": order,
        "reason": "Changed plan",
        "seat_ids": [],
        "unassigned_count": 0,
        **choice,
    }
    return sid, path, form


async def token(c, path, form, route):
    reply = await post(c, path + "/preview", form)
    assert reply.is_success, reply.text
    assert reply.json()["route"] == route and reply.json()["cap_cents"] == 5500
    return {**form, "confirmed_digest": reply.json()["confirmed_digest"]}


async def test_b1_preview_drift_replay_and_hold(procurement, monkeypatch):
    c = procurement
    parent, order = await purchased_unassigned(c)
    sid, path, form = await source(c, parent, order, unassigned_count=1)
    result = await discover(c, sid, intent="seat_refund")
    assert result.is_success, result.text
    assert result.json()["orders"][0]["unassigned_count"] == 2
    assert (await post(c, path + "/preview", {**form, "seat_ids": ["x", "x"]})).status_code == 422
    body = await token(c, path, form, "b1")
    key = str(uuid4())
    for field in ("owner_id", "payment_proof", "decision_actor", "amount_cents"):
        rejected = await post(c, path, {**body, field: 5500}, key=key)
        assert rejected.status_code == 422, rejected.text
    assert (await post(c, path, {**body, "reason": "changed"}, key=key)).status_code == 409
    assert (await discover(c, sid, intent="seat_refund")).json()["cases"] == []
    saved = await post(c, path, body, key=key)
    assert saved.is_success, saved.text
    assert saved.json()["status"] == "awaiting_approval" and saved.json()["refund_request_id"]
    assert (await post(c, path, body, key=key)).json() == saved.json()
    assert (await post(c, path, body)).status_code == 409
    assert (await discover(c, sid, intent="seat_refund")).json()["orders"][0][
        "unassigned_count"
    ] == 1
    assert not c["store"].snapshot(c["tenant"])["refunds"]

    refund_id = saved.json()["refund_request_id"]
    readable = c["service"].readable

    async def deny_child(row, subject, conn=None):
        if row["id"] == refund_id:
            assert conn.info.transaction_status == TransactionStatus.IDLE
            raise ApprovalError(404, "approval_not_found")
        return await readable(row, subject, conn=conn)

    monkeypatch.setattr(c["service"], "readable", deny_child)
    replay = await post(c, path, body, key=key)
    assert replay.is_success, replay.text
    views = [
        replay.json(),
        (await projection(c, parent["id"])).json()["cases"][0],
        (await discover(c, sid, intent="seat_refund")).json()["cases"][0],
    ]
    assert all(view["case_id"] == saved.json()["case_id"] for view in views)
    assert all(view["refund_request_id"] is None for view in views)
    assert saved.json()["refund_status"] is not None
    assert all(view["refund_status"] == saved.json()["refund_status"] for view in views)


async def projection(c, rid, *, who="emp"):
    return await c["client"].get(f"/v1/procurement/requests/{rid}/seat-refunds", headers=auth(who))


async def test_b2_requires_staff_and_proven_stop_before_review(aftercare):  # noqa: F811
    c = aftercare
    parent, seat, order = await paid_seat(c)
    sid, path, form = await source(c, parent, order["id"], seat_ids=[seat["id"]])
    initial = await discover(c, sid, intent="seat_refund")
    assert initial.is_success and initial.json()["orders"][0]["seats"][0]["status"] == "active"
    body = await token(c, path, form, "b2")
    saved = await post(c, path, body)
    assert saved.is_success, saved.text
    case = saved.json()["case_id"]
    assert saved.json()["status"] == "pending_stop" and not saved.json()["review_id"]
    refresh = f"{path}/{case}/refresh"
    assert (await post(c, refresh, {})).json()["status"] == "pending_stop"
    stop_path = f"/v1/assistant/seat-refund-cases/{case}/stops/{seat['id']}"
    assert (await c["client"].get(stop_path, headers=auth("emp"))).status_code == 403
    employee = await projection(c, parent["id"])
    assert employee.is_success, employee.text
    assert employee.json()["reviews"] == []
    assert employee.json()["cases"][0]["stops"][0]["can_handle_stop"] is False
    staff_view = await projection(c, parent["id"], who="finance")
    assert staff_view.is_success, staff_view.text
    projected_stop = staff_view.json()["cases"][0]["stops"][0]
    assert projected_stop["can_handle_stop"] is True and projected_stop["handle_url"] == stop_path
    staff = await c["client"].get(stop_path, headers=auth("finance"))
    assert staff.is_success, staff.text
    stop_body = {"resource_version": staff.json()["resource_version"]}
    stop = await post(c, stop_path, stop_body, who="finance")
    assert stop.is_success, stop.text
    rid = stop.json()["request_id"]
    assert (await post(c, stop_path, stop_body, who="finance")).json()["request_id"] == rid
    async with c["service"].connection() as conn:
        row = await c["service"].row(conn, rid, c["subjects"]["finance"])
    approved = await decide(c, rid, row["plan_hash"], "access", "lead")
    assert approved.is_success, approved.text
    c["jobs"].gateway_factory = lambda settings, _: McpToolGateway(
        settings,
        "Bearer service",
        authorizer=CallAuthorizer("isolated-grant-secret"),
    )
    assert await drive(c, rid) == "succeeded"
    projected = (await projection(c, parent["id"], who="finance")).json()
    assert projected["cases"][0]["status"] == "manual_review_required", projected
    review = projected["reviews"][0]
    assert review["can_resolve"] is True and review["version"] == 1
    assert review["cap_cents"] == 5500 and review["execution_request_id"] is None
    assert (await projection(c, parent["id"])).json()["reviews"][0]["can_resolve"] is False
    assert (await projection(c, parent["id"], who="limited")).json()["reviews"][0][
        "can_resolve"
    ] is False
    await c["jobs"].run(rid)
    assert (await projection(c, parent["id"], who="finance")).json() == projected
    advanced = await post(c, refresh, {})
    assert advanced.is_success, advanced.text
    assert advanced.json()["status"] == "manual_review_required" and advanced.json()["review_id"]
    assert (await post(c, refresh, {})).json() == advanced.json()
    state = c["store"].snapshot(c["tenant"])
    assert state["seats"][seat["id"]]["active"] is False and not state["refunds"]


async def test_unknown_allocation_blocks_refund_with_original_check_link(procurement):
    c = procurement
    parent, order = await purchased_unassigned(c)
    sid, path, form = await source(c, parent, order, unassigned_count=1)
    body = await token(c, path, form, "b1")
    batch = await submit_reuse(c, order, "peer")
    assert (await decide(c, batch["id"], batch["plan_hash"], "procurement", "lead")).is_success
    assert (await interrupted_worker(c, batch["id"]))["outcome_unknown"]
    url = f"/v1/procurement/requests/{parent['id']}/allocation-check"
    options = (await discover(c, sid, intent="seat_refund")).json()
    assert options["outcome_unknown"] and options["allocation_check_url"] == url
    for endpoint, payload in ((path + "/preview", form), (path, body)):
        response = await post(c, endpoint, payload)
        assert response.status_code == 409, response.text
        assert response.json()["allocation_check_url"] == url
    assert (await projection(c, parent["id"])).json() == {"cases": [], "reviews": []}


async def test_two_holders_need_two_successful_stop_children(aftercare):  # noqa: F811
    c = aftercare
    parent, order = await paid_stock(c, quantity=2)
    await deliver_batch(c, parent, batch_body(order, ["emp", "peer"]))
    stock = c["store"].snapshot(c["tenant"])
    seats = sorted(stock["seats"])
    assert len(seats) == 2
    _, path, form = await source(c, {"id": parent}, order, who="hr", seat_ids=seats)
    preview = await post(c, path + "/preview", form, who="hr")
    assert preview.is_success, preview.text
    assert preview.json()["route"] == "b2" and preview.json()["cap_cents"] == 11000
    saved = await post(
        c, path, {**form, "confirmed_digest": preview.json()["confirmed_digest"]}, who="hr"
    )
    assert saved.is_success, saved.text
    case = saved.json()["case_id"]
    c["jobs"].gateway_factory = lambda settings, _: McpToolGateway(
        settings, "Bearer service", authorizer=CallAuthorizer("isolated-grant-secret")
    )
    holders, children = set(), set()
    for index, seat in enumerate(seats):
        url = f"/v1/assistant/seat-refund-cases/{case}/stops/{seat}"
        work = await c["client"].get(url, headers=auth("finance"))
        assert work.is_success, work.text
        holders.add(work.json()["holder_person_id"])
        result = await post(
            c, url, {"resource_version": work.json()["resource_version"]}, who="finance"
        )
        assert result.is_success, result.text
        rid = result.json()["request_id"]
        children.add(rid)
        async with c["service"].connection() as conn:
            row = await c["service"].row(conn, rid, c["subjects"]["finance"])
        assert row["snapshot"]["seat_aftercare"]["selection"]["seat_id"] == seat
        assert (await decide(c, rid, row["plan_hash"], "access", "lead")).is_success
        assert await drive(c, rid) == "succeeded"
        state = (await projection(c, parent, who="finance")).json()
        assert len(state["reviews"]) == index
        assert state["cases"][0]["status"] == (
            "manual_review_required" if index else "pending_stop"
        )
    assert holders == {"emp", "peer"} and len(children) == 2
    assert not c["store"].snapshot(c["tenant"])["refunds"]


async def test_released_inactive_seat_competes_with_unassigned_hold(aftercare):  # noqa: F811
    c = aftercare
    parent, order = await paid_stock(c, quantity=2)
    await deliver_batch(c, parent, batch_body(order, ["emp", "peer"]))
    active, stopped = sorted(c["store"].snapshot(c["tenant"])["seats"])
    sid, path, form = await source(c, {"id": parent}, order, who="hr", seat_ids=[stopped])

    async def preview(selection):
        return await post(c, path + "/preview", selection, who="hr")

    original_preview = await preview(form)
    assert original_preview.is_success, original_preview.text
    original = await post(
        c, path, {**form, "confirmed_digest": original_preview.json()["confirmed_digest"]}, who="hr"
    )
    assert original.is_success, original.text
    case = original.json()["case_id"]
    url = f"/v1/assistant/seat-refund-cases/{case}/stops/{stopped}"
    work = await c["client"].get(url, headers=auth("finance"))
    assert work.is_success, work.text
    stop = await post(c, url, {"resource_version": work.json()["resource_version"]}, who="finance")
    assert stop.is_success, stop.text
    rid = stop.json()["request_id"]
    async with c["service"].connection() as conn:
        row = await c["service"].row(conn, rid, c["subjects"]["finance"])
    assert (await decide(c, rid, row["plan_hash"], "access", "lead")).is_success
    c["jobs"].gateway_factory = lambda settings, _: McpToolGateway(
        settings, "Bearer service", authorizer=CallAuthorizer("isolated-grant-secret")
    )
    assert await drive(c, rid) == "succeeded"
    review = (await projection(c, parent, who="finance")).json()["reviews"][0]
    rejected = await post(
        c,
        f"/v1/procurement/manual-reviews/{review['review_id']}/resolve",
        {"expected_version": review["version"], "decision": "reject", "reason": "Try again later"},
        who="finance",
    )
    assert rejected.is_success, rejected.text
    assert rejected.json()["status"] == "rejected"
    direct = await c["client"].get(f"/v1/approval-requests/{rid}", headers=auth("hr"))
    assert direct.status_code in {403, 404}, direct.text

    before = (await discover(c, sid, intent="seat_refund", who="hr")).json()
    assert before["orders"][0]["unassigned_count"] == 1
    boundary = {**form, "seat_ids": [active, stopped]}
    exact = await preview(boundary)
    assert exact.is_success, exact.text
    assert exact.json()["cap_cents"] == 11000
    over = {**boundary, "unassigned_count": 1}
    unavailable = await preview(over)
    assert unavailable.status_code == 409, unavailable.text
    assert unavailable.json()["detail"] == "seat_refund_capacity_changed"
    key = str(uuid4())
    body = {**boundary, "confirmed_digest": exact.json()["confirmed_digest"]}
    submit_over = await post(c, path, {**body, "unassigned_count": 1}, key=key, who="hr")
    assert submit_over.status_code == 409, submit_over.text
    assert submit_over.json()["detail"] == "seat_refund_capacity_changed"
    assert (await discover(c, sid, intent="seat_refund", who="hr")).json() == before

    first = await post(c, path, body, key=key, who="hr")
    assert first.is_success, first.text
    assert first.json()["status"] == "pending_stop" and first.json()["seat_units"] == 2
    replay = await post(c, path, body, key=key, who="hr")
    assert replay.is_success and replay.json() == first.json()
    after = (await discover(c, sid, intent="seat_refund", who="hr")).json()
    assert after["orders"][0]["unassigned_count"] == 0
    assert len(after["cases"]) == 2
    scoped = next(case for case in after["cases"] if case["case_id"] == first.json()["case_id"])
    assert scoped == first.json()
    assert next(s for s in scoped["stops"] if s["seat_id"] == stopped) == {
        "seat_id": stopped,
        "request_id": None,
        "status": "stopped",
    }
