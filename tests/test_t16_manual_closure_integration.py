"""Manual procurement closure preserves the known outcome without supplier writes."""

import json
from asyncio import Event, create_task, gather, sleep, wait_for
from uuid import uuid4

import httpx
import pytest

from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_completion_integration import post
from tests.test_p7_operations_integration import facts
from tests.test_p7_procurement_integration import decide, procurement
from tests.test_t14_paid_allocation_integration import batch_body
from tests.test_t15_allocation_unknown_verification_integration import confirm_peer

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration

CONVERSATIONS = "/v1/assistant/conversations"
REQUESTS = "/v1/procurement/requests"


def _ok(response):
    assert response.status_code == 200
    return response.json()


async def _get(c, path, who="hr"):
    return _ok(await c["client"].get(path, headers=auth(who)))


async def _submit_unassigned_seats(c):
    client = c["client"]
    owner = auth("hr")
    conversation = _ok(
        await client.post(
            CONVERSATIONS,
            headers={**owner, "Idempotency-Key": str(uuid4())},
            json={"business_type": "procurement"},
        )
    )
    sid = conversation["id"]
    _ok(
        await client.post(
            f"{CONVERSATIONS}/{sid}/turns",
            headers=owner,
            json={
                "expected_version": conversation["version"],
                "turn_key": str(uuid4()),
                "content": "先买 3 席 ci-seat，人员下周再定，用于研发，预算不超过165元",
                "facts": {"procurement_item_id": "ci-seat"},
            },
        )
    )
    workspace_path = f"{CONVERSATIONS}/{sid}/procurement-workspace"
    workspace = await _get(c, workspace_path)
    draft = workspace["draft"]
    assert draft["assignment_intent"] == "buy_then_assign"
    assert draft["lines"] == [{"item_id": "ci-seat", "quantity": 3, "assignee_ids": []}]
    demand = {"expected_version": workspace["version"], "draft": draft}
    price = _ok(await client.post(f"{workspace_path}/quote", json=demand, headers=owner))
    assert price["total_cents"] == 16500
    submission = _ok(
        await client.post(
            f"{workspace_path}/submit",
            json={**demand, "expected_total_cents": 16500, "quote": price["quote"]},
            headers={**owner, "Idempotency-Key": str(uuid4())},
        )
    )
    return sid, submission["request_ref"]["id"]


async def _buy_unassigned_seats(c):
    sid, root = await _submit_unassigned_seats(c)
    original = await _get(c, f"/v1/approval-requests/{root}")
    approved = await decide(c, root, original["plan_hash"], "procurement", "lead")
    assert approved.is_success
    await c["jobs"].run(root)
    bought = (await _get(c, f"/v1/approval-requests/{root}"))["procurement_result"]
    [order] = bought["orders"]
    assert (bought["delivered_seats"], bought["expected_seats"], bought["pending_seats"]) == (
        0,
        3,
        3,
    )
    return sid, root, order


async def _approve_batch(c, root, order, recipient):
    batch = _ok(
        await post(c, f"{REQUESTS}/{root}/revise", batch_body(order, [recipient]), who="hr")
    )
    approved = await decide(c, batch["id"], batch["plan_hash"], "procurement", "lead")
    assert approved.is_success
    return batch["id"]


async def _drop_third_binding(c, batch):
    sent = []

    async def timeout_before_supplier(request):
        if request.method == "POST" and request.url.path == "/v1/money/seats":
            sent.append(True)
            raise httpx.ReadTimeout("dropped before supplier commit", request=request)

    hooks = c["provider"].event_hooks["request"]
    hooks.append(timeout_before_supplier)
    try:
        await c["jobs"].run(batch)
    finally:
        hooks.remove(timeout_before_supplier)
    assert sent == [True]
    child = await _get(c, f"/v1/approval-requests/{batch}")
    [binding] = [s for s in child["execution"]["steps"] if s["operation"] == "money.bind_seat"]
    assert binding["outcome_unknown"] is True


def _assert_closure(mc, reason, order, *, peer_name="小陈"):
    # Keep the serialized closure out of assertion diagnostics, even on a leak.
    credential_free = "cf7:" not in json.dumps(mc, ensure_ascii=False)
    assert credential_free, "manual closure exposed a credential"
    assert mc["reason"] == reason
    assert mc["actor"] == "security"
    assert mc["closed_at"]
    assert (mc["expected_seats"], mc["delivered_seats"], mc["unverified_seats"]) == (3, 2, 1)
    assert mc["orders"] == [order]
    assert len(mc["seats"]) == 3
    assert sorted(s["person_id"] for s in mc["seats"] if s["status"] == "delivered") == [
        "emp",
        "lead",
    ]
    [unknown] = [s for s in mc["seats"] if s["status"] == "unverified_at_closure"]
    assert {k: unknown[k] for k in ("person_id", "display_name", "order_id", "item_id")} == {
        "person_id": "peer",
        "display_name": peer_name,
        "order_id": order,
        "item_id": "ci-seat",
    }


async def test_manual_close_at_two_of_three_exits_todos_and_preserves_unverified_third_seat(
    procurement,
):
    c = procurement
    sid, root, order = await _buy_unassigned_seats(c)
    detail_path = f"/v1/approval-requests/{root}"
    unfinished_path = f"{CONVERSATIONS}/{sid}/unfinished"
    await confirm_peer(c)
    for recipient in ("emp", "lead"):
        await c["jobs"].run(await _approve_batch(c, root, order, recipient))
    partial = (await _get(c, detail_path))["procurement_result"]
    assert (partial["delivered_seats"], partial["expected_seats"], partial["pending_seats"]) == (
        2,
        3,
        1,
    )

    third = await _approve_batch(c, root, order, "peer")
    before_timeout = await facts(c, root)
    await _drop_third_binding(c, third)
    hr_before = await _get(c, detail_path)
    result = hr_before["procurement_result"]
    assert (
        result["delivered_seats"],
        result["expected_seats"],
        result["pending_verification_seats"],
        result["pending_seats"],
    ) == (2, 3, 1, 0)
    [pending] = result["pending_verification"]
    assert (pending["batch_request_id"], pending["person_id"], pending["display_name"]) == (
        third,
        "peer",
        "小陈",
    )
    security_before = await _get(c, detail_path, "security")
    admin_before = await _get(c, detail_path, "admin")
    unfinished = await _get(c, unfinished_path)
    assert third in {row["request_ref"]["id"] for row in unfinished["items"]}
    followup_path = f"{CONVERSATIONS}/{sid}/followup/approval/{root}"
    feed_before = await _get(c, followup_path)
    assert feed_before["facts"]["progress"]["state"] == "partial"
    assert "review_remaining" in {action["id"] for action in feed_before["actions"]}
    [listed_before] = [row for row in (await _get(c, REQUESTS))["items"] if row["id"] == root]
    assert "manual_closure" not in listed_before
    before = await facts(c, root)
    assert len(before["supplier"]["seats"]) == 2
    assert before["supplier"]["seats"] == before_timeout["supplier"]["seats"]
    no_third_receipt = before["receipts"] == before_timeout["receipts"]
    assert no_third_receipt, "an interrupted third seat must not create a supplier receipt"

    reason = "第三席超时未核实，经核对按当前 2/3 人工结案"
    resp = await c["client"].post(
        f"{REQUESTS}/{root}/manual-close",
        headers={**auth("security"), "Idempotency-Key": str(uuid4())},
        json={"reason": reason},
    )
    assert resp.status_code == 200, "POST /v1/procurement/requests/{root}/manual-close"
    # Check the route first; the permission snapshots still describe the state before closure.
    assert security_before["can_manual_close"] is True
    assert admin_before["can_manual_close"] is True
    assert hr_before["can_manual_close"] is False
    mc = resp.json()["manual_closure"]
    _assert_closure(mc, reason, order, peer_name="peer")

    reopened = await _get(c, detail_path)
    _assert_closure(reopened["manual_closure"], reason, order)
    assert reopened["manual_closure"]["closed_at"] == mc["closed_at"]
    result = reopened["procurement_result"]
    assert (result["delivered_seats"], result["expected_seats"]) == (2, 3)
    assert result["status"] != "delivered"
    for action in (
        "can_revise",
        "can_check_allocation",
        "can_manual_close",
        "can_return_correction",
    ):
        assert reopened[action] is False, action
    assert reopened["allocation_scope"]["available"] is False
    assert (await _get(c, unfinished_path)) == {"items": []}

    feed = await _get(c, followup_path)
    assert feed["facts"]["progress"]["state"] == "manually_closed"
    assert feed["facts"]["remaining"] is None
    [action] = feed["actions"]
    assert action["id"] == "open_request"
    assert action["requires_confirmation"] is False
    [listed_after] = [row for row in (await _get(c, REQUESTS))["items"] if row["id"] == root]
    listed_closure = listed_after["manual_closure"]
    assert listed_closure["reason"] == reason
    assert (listed_closure["delivered_seats"], listed_closure["unverified_seats"]) == (2, 1)
    assert all(
        seat["batch_request_id"] is seat["person_id"] is seat["display_name"] is None
        for seat in listed_closure["seats"]
    )

    after = await facts(c, root)
    for field in ("orders", "balance_cents", "seats"):
        unchanged = after["supplier"][field] == before["supplier"][field]
        assert unchanged, f"manual closure changed supplier {field}"
    for field in ("ledger", "receipts"):
        unchanged = after[field] == before[field]
        assert unchanged, f"manual closure changed {field}"


REASON = "核对后按当前结果人工结案"
CLOSED = "reconciliation_already_closed"


async def _close(c, request_id, reason=REASON, *, who="security", key=None):
    return await post(
        c, f"{REQUESTS}/{request_id}/manual-close", {"reason": reason}, who=who, key=key
    )


def _reject(response, status, detail=None):
    assert response.status_code == status
    if detail:
        assert response.json()["detail"] == detail


async def _deliver(c, root, order, *people):
    for person in people:
        await c["jobs"].run(await _approve_batch(c, root, order, person))


async def test_manual_close_idempotency_and_unassigned_seat(procurement):
    c = procurement
    _, root, order = await _buy_unassigned_seats(c)
    await _deliver(c, root, order, "emp", "lead")
    result = (await _get(c, f"/v1/approval-requests/{root}"))["procurement_result"]
    assert (result["delivered_seats"], result["pending_seats"]) == (2, 1)
    assert result.get("pending_verification_seats", 0) == 0
    for reason in ("", "   "):
        _reject(await _close(c, root, reason), 422)

    key = str(uuid4())
    closure = _ok(await _close(c, root, key=key))["manual_closure"]
    safe = "cf7:" not in json.dumps(closure, ensure_ascii=False)
    assert safe
    assert (closure["expected_seats"], closure["delivered_seats"], closure["unverified_seats"]) == (
        3,
        2,
        1,
    )
    [unassigned] = [seat for seat in closure["seats"] if seat["status"] == "unverified_at_closure"]
    assert (unassigned["person_id"], unassigned["order_id"], unassigned["item_id"]) == (
        None,
        order,
        "ci-seat",
    )
    replay = _ok(await _close(c, root, key=key))["manual_closure"]
    matches = replay == closure
    assert matches, "same key and reason must replay the original closure"
    _reject(
        await _close(c, root, "原因已变化", key=key), 409, "procurement_manual_close_key_conflict"
    )
    _reject(await _close(c, root), 409, "procurement_manual_close_already_closed")


async def test_manual_close_rechecks_real_opa_and_respects_directory_scope(procurement, opa_server):
    c = procurement
    _, root, order = await _buy_unassigned_seats(c)
    await confirm_peer(c)
    await _deliver(c, root, order, "emp", "lead")
    third = await _approve_batch(c, root, order, "peer")
    await _drop_third_binding(c, third)
    detail_path = f"/v1/approval-requests/{root}"
    assert (await _get(c, detail_path, "security"))["can_manual_close"] is True
    _reject(await _close(c, root, who="hr"), 403, "procurement_manual_close_forbidden")

    module = f"/v1/policies/t16-revoke-{uuid4().hex}"
    rule = f"""package caseflow.authz
import rego.v1
_hard_deny if {{
    input.action == "approval.resolve"
    input.user.tenant == {json.dumps(c["tenant"])}
    input.user.id == "security"
}}
_hard_deny if {{
    input.action == "approval.read"
    input.resource.id == {json.dumps(root)}
    input.user.tenant == {json.dumps(c["tenant"])}
    input.user.id == "admin"
}}
"""
    key = str(uuid4())
    async with httpx.AsyncClient(base_url=opa_server, trust_env=False) as opa:
        try:
            _ok(await opa.put(module, content=rule, headers={"Content-Type": "text/plain"}))
            assert (await _get(c, detail_path, "security"))["can_manual_close"] is False
            _reject(await _close(c, root, key=key), 403, "procurement_manual_close_forbidden")
            _reject(await _close(c, root, who="admin"), 404, "approval_not_found")
        finally:
            removed = await opa.delete(module)
            assert removed.status_code == 200

    assert (await _get(c, detail_path, "security"))["can_manual_close"] is True
    _ok(await _close(c, root, key=key))
    for who, name in (("security", "peer"), ("hr", "小陈")):
        directory = (await _get(c, "/v1/procurement/people", who))["items"]
        names = {row["id"]: row.get("display_name") or row["id"] for row in directory}
        closure = (await _get(c, detail_path, who))["manual_closure"]
        assert names.get("peer", "peer") == name
        _assert_closure(closure, REASON, order, peer_name=name)


async def test_manual_close_leaves_independent_partial_refund_available(procurement):
    c = procurement
    _, root, order = await _buy_unassigned_seats(c)
    root_path = f"/v1/approval-requests/{root}"
    before = (await _get(c, root_path))["procurement_result"]
    # P7 sends any activated order to manual review, so exercise an unopened order.
    assert (before["delivered_seats"], before["pending_seats"]) == (0, 3)
    assert not before.get("pending_verification")
    _ok(await _close(c, root))
    original = await _get(c, root_path)
    assert original["refundable_orders"] == [order]
    before_supplier = c["store"].snapshot(c["tenant"])

    path, key = f"{REQUESTS}/{root}/refunds", str(uuid4())
    body = {"order_id": order, "amount_cents": 5500, "reason": "未开通部分退款"}
    row = _ok(await post(c, path, body, who="hr", key=key))
    child = row["id"]
    _reject(await _close(c, child), 409, "procurement_manual_close_root_required")
    assert [g["gate_id"] for g in row["gates"]] == ["procurement", "finance"]
    _ok(await decide(c, child, row["plan_hash"], "procurement", "lead"))
    await c["jobs"].run(child)
    child_path = f"/v1/approval-requests/{child}"
    assert (await _get(c, child_path))["status"] == "awaiting_approval"
    _ok(await decide(c, child, row["plan_hash"], "finance", "finance"))
    await c["jobs"].run(child)
    assert (await _get(c, child_path))["status"] == "succeeded"
    assert _ok(await post(c, path, body, who="hr", key=key))["id"] == child
    await c["jobs"].run(child)

    after_supplier = c["store"].snapshot(c["tenant"])
    assert len(after_supplier["refunds"]) == 1
    assert after_supplier["balance_cents"] - before_supplier["balance_cents"] == 5500
    assert after_supplier["seats"] == before_supplier["seats"]
    unchanged = (await _get(c, root_path))["manual_closure"] == original["manual_closure"]
    assert unchanged, "independent refund must not change the closure snapshot"


@pytest.mark.parametrize("revoked", [False, True], ids=["allowed", "revoked"])
async def test_allocation_check_projects_manual_close_permission(procurement, opa_server, revoked):
    c = procurement
    _, root, order = await _buy_unassigned_seats(c)
    await confirm_peer(c)
    await _deliver(c, root, order, "emp", "lead")
    third = await _approve_batch(c, root, order, "peer")
    await _drop_third_binding(c, third)
    initial = await _get(c, f"/v1/approval-requests/{root}", "security")
    delivery = initial["procurement_result"]
    assert (delivery["delivered_seats"], delivery["pending_verification_seats"]) == (2, 1)

    module = f"/v1/policies/t16-check-{uuid4().hex}"
    rule = f"""package caseflow.authz
import rego.v1
_hard_deny if {{
    input.action == "approval.resolve"
    input.user.tenant == {json.dumps(c["tenant"])}
    input.user.id == "security"
}}
"""
    async with httpx.AsyncClient(base_url=opa_server, trust_env=False) as opa:
        if revoked:
            _ok(await opa.put(module, content=rule, headers={"Content-Type": "text/plain"}))
        try:
            checked = _ok(
                await c["client"].post(
                    f"{REQUESTS}/{root}/allocation-check", headers=auth("security")
                )
            )
            assert checked["verification"]["outcome"] == "verified_not_committed"
            assert checked["procurement_result"]["delivered_seats"] == 2
            assert checked["can_manual_close"] is (not revoked)
        finally:
            if revoked:
                assert (await opa.delete(module)).status_code == 200


@pytest.mark.parametrize("kind", ["allocation", "revision", "refund"])
async def test_manual_close_requires_original_request(procurement, kind):
    c = procurement
    _, root, order = await _buy_unassigned_seats(c)
    if kind == "allocation":
        child = await _approve_batch(c, root, order, "emp")
    else:
        if kind == "refund":
            path = f"{REQUESTS}/{root}/refunds"
            body = {"order_id": order, "amount_cents": 5500, "reason": "未开通部分退款"}
        else:
            path = f"{REQUESTS}/{root}/revise"
            body = batch_body(order, ["emp"])
            del body["allocation_order_id"]
            detail = await _get(c, f"/v1/approval-requests/{root}")
            body["payment_proof"] = detail["revision_scope"]["payment_proof"]
        child = _ok(await post(c, path, body, who="hr"))["id"]
    assert child != root
    _reject(await _close(c, child), 409, "procurement_manual_close_root_required")


async def test_manual_close_rejects_active_worker_and_full_delivery(procurement):
    c = procurement
    _, root, order = await _buy_unassigned_seats(c)
    await confirm_peer(c)
    await _deliver(c, root, order, "emp", "lead")
    third = await _approve_batch(c, root, order, "peer")
    _reject(await _close(c, root), 409, "procurement_manual_close_execution_active")
    entered, release = Event(), Event()

    async def hold_supplier(request):
        if request.method == "POST" and request.url.path == "/v1/money/seats":
            entered.set()
            await release.wait()

    hooks = c["provider"].event_hooks["request"]
    hooks.append(hold_supplier)
    task = create_task(c["jobs"].run(third))
    try:
        await wait_for(entered.wait(), 10)
        assert (await _get(c, f"/v1/approval-requests/{root}", "security"))[
            "can_manual_close"
        ] is False
        _reject(await _close(c, root), 409, "procurement_manual_close_execution_active")
    finally:
        release.set()
        try:
            await task
        finally:
            hooks.remove(hold_supplier)
    result = (await _get(c, f"/v1/approval-requests/{root}"))["procurement_result"]
    assert (result["delivered_seats"], result["expected_seats"], result["status"]) == (
        3,
        3,
        "delivered",
    )
    _reject(await _close(c, root), 409, "procurement_manual_close_not_required")


@pytest.mark.parametrize("run_state", ["retry_waiting", "compensating", "compensation_waiting"])
async def test_manual_close_rejects_durable_retry_and_compensation_states(procurement, run_state):
    c = procurement
    _, root, _ = await _buy_unassigned_seats(c)
    # Paid procurement cannot enter compensation through its normal happy path.
    # Drive the guard from the durable journal states it can encounter after restart.
    async with c["service"].connection() as conn:
        changed = await conn.execute(
            "UPDATE execution_runs SET journal=jsonb_set(journal,'{status}',to_jsonb(%s::text)) "
            "WHERE request_id=%s",
            (run_state, root),
        )
        assert changed.rowcount == 1
    assert (await _get(c, f"/v1/approval-requests/{root}", "security"))["can_manual_close"] is False
    _reject(await _close(c, root), 409, "procurement_manual_close_execution_active")


async def test_manual_close_freezes_actions_assistant_and_worker(procurement):
    c = procurement
    sid, root, order = await _buy_unassigned_seats(c)
    await confirm_peer(c)
    await _deliver(c, root, order, "emp", "lead")
    third = await _approve_batch(c, root, order, "peer")
    await _drop_third_binding(c, third)
    ap = f"/v1/approval-requests/{root}"
    before = await _get(c, ap)
    _ok(await _close(c, root))
    calls = []

    async def observe_supplier(request):
        calls.append(request.method)

    hooks = c["provider"].event_hooks["request"]
    hooks.append(observe_supplier)
    try:
        for request_id in (root, third):
            checked = await c["client"].post(
                f"{REQUESTS}/{request_id}/allocation-check", headers=auth("hr")
            )
            _reject(checked, 409, CLOSED)
        assert not calls, "manual closure must block verification before any supplier call"
        revised = await post(c, f"{REQUESTS}/{root}/revise", batch_body(order, ["peer"]), who="hr")
        _reject(revised, 409, CLOSED)
        corrected = await c["client"].post(
            f"{ap}/return-for-correction",
            headers=auth("lead"),
            json={
                "operation_key": str(uuid4()),
                "source_version": before["plan_hash"],
                "gate_id": "procurement",
                "reason": "核对剩余席位",
                "fields": ["assignee_ids"],
            },
        )
        _reject(corrected, 409, CLOSED)

        conversation_path = f"{CONVERSATIONS}/{sid}"
        start = await _get(c, conversation_path)
        _ok(
            await post(
                c,
                f"{conversation_path}/turns",
                {
                    "turn_key": str(uuid4()),
                    "expected_version": start["version"],
                    "content": "把原申请改成 2 席",
                },
                who="hr",
            )
        )
        current = await _get(c, conversation_path)
        turn = current["turns"][-1]
        assert "已人工结案" in turn["revision_blocked"]
        assert not turn.get("revision_draft")
        assert current["submissions"] == start["submissions"]
        assert current["proposals"] == start["proposals"]
        assert current["requirement_state"] == start["requirement_state"]

        async def jobs_state():
            async with c["service"].connection() as conn:
                return await (
                    await conn.execute(
                        "SELECT j.request_id,j.status,j.runs,j.due_at,r.journal "
                        "FROM background_jobs j LEFT JOIN execution_runs r USING(request_id) "
                        "WHERE j.request_id=ANY(%s) ORDER BY j.request_id",
                        ([root, third],),
                    )
                ).fetchall()

        # Simulate a stale reschedule: the future job is only eligible through unknown-outcome
        # recovery. The closure must exclude it there and leave the execution journal untouched.
        async with c["service"].connection() as conn:
            changed = await conn.execute(
                "UPDATE background_jobs SET status='waiting',due_at=now()+interval '1 day' "
                "WHERE request_id=%s",
                (third,),
            )
            assert changed.rowcount == 1
        jobs_before = await jobs_state()
        assert {row["request_id"] for row in jobs_before} == {root, third}
        assert not {root, third}.intersection(await c["jobs"].due())
        await c["jobs"].run(root)
        await c["jobs"].run(third)
        unchanged = await jobs_state() == jobs_before
        assert unchanged, "closed requests must not advance jobs or execution journals"
        result = (await _get(c, ap))["procurement_result"]
        assert (result["delivered_seats"], result["expected_seats"]) == (2, 3)
        assert result["status"] != "delivered"
        assert not calls
    finally:
        hooks.remove(observe_supplier)


async def test_closed_batch_projection_and_read_scope(procurement, opa_server):
    c = procurement
    _, root, order = await _buy_unassigned_seats(c)
    await confirm_peer(c)
    await _deliver(c, root, order, "emp", "lead")
    third = await _approve_batch(c, root, order, "peer")
    await _drop_third_binding(c, third)
    _ok(await _close(c, root))
    path = f"/v1/approval-requests/{root}"
    original = (await _get(c, path, "security"))["manual_closure"]
    module = f"/v1/policies/t16-batch-read-{uuid4().hex}"
    rule = f"""package caseflow.authz
import rego.v1
_hard_deny if {{
    input.action == "approval.read"
    input.resource.id == {json.dumps(third)}
    input.user.tenant == {json.dumps(c["tenant"])}
    input.user.id == "security"
}}
"""
    async with httpx.AsyncClient(base_url=opa_server, trust_env=False) as opa:
        _ok(await opa.put(module, content=rule, headers={"Content-Type": "text/plain"}))
        try:
            closure = (await _get(c, path, "security"))["manual_closure"]
            assert closure["reason"] == REASON
            counts = tuple(
                closure[k] for k in ("expected_seats", "delivered_seats", "unverified_seats")
            )
            assert counts == (3, 2, 1)
            [hidden] = [s for s in closure["seats"] if s["status"] == "unverified_at_closure"]
            assert (hidden["batch_request_id"], hidden["person_id"], hidden["display_name"]) == (
                None,
                None,
                None,
            )
            assert (hidden["order_id"], hidden["item_id"]) == (order, "ci-seat")
            visible = [s for s in closure["seats"] if s["status"] == "delivered"]
            assert visible == [s for s in original["seats"] if s["status"] == "delivered"]
        finally:
            assert (await opa.delete(module)).status_code == 200
    restored = (await _get(c, path, "security"))["manual_closure"]
    assert restored == original


@pytest.mark.parametrize("revoke", ["policy", "member"])
async def test_manual_close_rechecks_authority_after_lock_contention(
    procurement, opa_server, revoke
):
    c = procurement
    _, root, _ = await _buy_unassigned_seats(c)
    member_sql = "UPDATE org_members SET active=%s WHERE tenant=%s AND id='security'"
    module = f"/v1/policies/t16-wait-{uuid4().hex}"
    rule = f"""package caseflow.authz
import rego.v1
_hard_deny if {{
    input.action == "approval.resolve"
    input.user.tenant == {json.dumps(c["tenant"])}
    input.user.id == "security"
}}
"""
    task = None
    changed = False
    async with httpx.AsyncClient(base_url=opa_server, trust_env=False) as opa:
        try:
            async with c["service"].session(f"procurement-manual-close:{root}") as (conn, _):
                task = create_task(_close(c, root))
                await sleep(0.4)
                assert not task.done(), "close must wait for a contended lock"
                if revoke == "policy":
                    _ok(await opa.put(module, content=rule, headers={"Content-Type": "text/plain"}))
                else:
                    update = await conn.execute(member_sql, (False, c["tenant"]))
                    assert update.rowcount == 1
                changed = True
            result = await wait_for(task, 10)
            async with c["service"].connection() as conn:
                closed = await (
                    await conn.execute(
                        "SELECT 1 FROM procurement_manual_closures "
                        "WHERE tenant=%s AND request_id=%s",
                        (c["tenant"], root),
                    )
                ).fetchone()
            detail = (
                "procurement_manual_close_forbidden" if revoke == "policy" else "subject_inactive"
            )
            _reject(result, 403, detail)
            assert closed is None
        finally:
            if task is not None and not task.done():
                task.cancel()
                await gather(task, return_exceptions=True)
            if changed and revoke == "policy":
                assert (await opa.delete(module)).status_code == 200
            elif changed:
                async with c["service"].connection() as conn:
                    await conn.execute(member_sql, (True, c["tenant"]))


@pytest.mark.parametrize("allocation", [False, True], ids=["revision", "paid-allocation"])
async def test_closed_root_replays_existing_procurement_operation(procurement, allocation):
    c = procurement
    _, root, order = await _buy_unassigned_seats(c)
    body = batch_body(order, ["emp"])
    if not allocation:
        del body["allocation_order_id"]
        detail = await _get(c, f"/v1/approval-requests/{root}")
        body["payment_proof"] = detail["revision_scope"]["payment_proof"]
    key, path = str(uuid4()), f"{REQUESTS}/{root}/revise"
    child = _ok(await post(c, path, body, who="hr", key=key))
    _ok(await decide(c, child["id"], child["plan_hash"], "procurement", "lead"))
    await c["jobs"].run(child["id"])
    assert (await _get(c, f"/v1/approval-requests/{child['id']}"))["status"] == "succeeded"
    _ok(await _close(c, root))
    before = await facts(c, root)
    assert _ok(await post(c, path, body, who="hr", key=key))["id"] == child["id"]
    _reject(await post(c, path, body, who="hr"), 409, CLOSED)
    unchanged = await facts(c, root) == before
    assert unchanged, "replay must not create requests, effects, or audit events"


async def test_manual_close_requires_procurement_execution(procurement):
    c = procurement
    _, root = await _submit_unassigned_seats(c)
    detail = await _get(c, f"/v1/approval-requests/{root}", "security")
    assert detail["status"] == "awaiting_approval"
    _reject(await _close(c, root), 409, "procurement_manual_close_not_eligible")
    assert detail["can_manual_close"] is False


async def test_closed_family_projects_terminal_state_and_blocks_recovery(procurement):
    c = procurement
    _, root, order = await _buy_unassigned_seats(c)
    third = await _approve_batch(c, root, order, "emp")
    await _drop_third_binding(c, third)
    _ok(await _close(c, root))
    path = "/v1/approval-requests"
    for request_id in (root, third):
        _reject(
            await c["client"].post(f"{path}/{request_id}/recover", headers=auth("hr")), 409, CLOSED
        )
    assert not {root, third}.intersection(await c["jobs"].due())
    [listed] = [row for row in (await _get(c, path))["items"] if row["id"] == third]
    for view in (listed, await _get(c, f"{path}/{third}")):
        assert view["manually_closed"] is True
        assert "manual_closure" not in view
        assert view["business"]["progress"]["next_action"] == "原采购已人工结案，后续办理已停止"


async def test_manual_close_authorizes_after_cold_initialization_wait(procurement, opa_server):
    from apps.api.approvals import get_approval_service
    from apps.api.procurement import router as procurement_router
    from apps.api.settings import get_settings
    from core.graph.approval_service import ApprovalService
    from fastapi import FastAPI

    c = procurement
    _, root, _ = await _buy_unassigned_seats(c)
    warm = c["service"]
    service = ApprovalService(
        warm.url,
        warm.policy,
        cipher=warm.cipher,
        pool=warm.pool,
        approvers_provider=warm.approvers_provider,
        settings_provider=warm.settings_provider,
    )
    api = FastAPI(exception_handlers=c["api"].exception_handlers)
    api.include_router(procurement_router)
    api.dependency_overrides.update(
        {get_approval_service: lambda: service, get_settings: lambda: c["holder"][0]}
    )
    module = f"/v1/policies/t16-cold-wait-{uuid4().hex}"
    rule = f"""package caseflow.authz
import rego.v1
_hard_deny if {{
    input.action == "approval.resolve"
    input.user.tenant == {json.dumps(c["tenant"])}
    input.user.id == "security"
}}
"""

    async def wait_for_setup():
        for _ in range(500):
            if service.setup_lock.locked():
                return
            await sleep(0.01)
        pytest.fail("close did not enter cold initialization")

    task = None
    installed = False
    async with (
        httpx.AsyncClient(base_url=opa_server, trust_env=False) as opa,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api), base_url="http://caseflow"
        ) as client,
    ):
        try:
            async with service.connection() as conn:
                await conn.execute("SELECT pg_advisory_lock(60424001)")
                try:
                    task = create_task(_close({"client": client}, root))
                    await wait_for(wait_for_setup(), 5)
                    await sleep(0.4)
                    assert not task.done(), "close must wait for cold initialization"
                    _ok(await opa.put(module, content=rule, headers={"Content-Type": "text/plain"}))
                    installed = True
                finally:
                    await conn.execute("SELECT pg_advisory_unlock(60424001)")
            result = await wait_for(task, 10)
            async with service.connection() as conn:
                closed = await (
                    await conn.execute(
                        "SELECT 1 FROM procurement_manual_closures "
                        "WHERE tenant=%s AND request_id=%s",
                        (c["tenant"], root),
                    )
                ).fetchone()
            _reject(result, 403, "procurement_manual_close_forbidden")
            assert closed is None
        finally:
            if task is not None and not task.done():
                task.cancel()
                await gather(task, return_exceptions=True)
            if installed:
                assert (await opa.delete(module)).status_code == 200


async def test_closed_batch_replays_committed_decision_without_effects(procurement):
    c = procurement
    _, root, order = await _buy_unassigned_seats(c)
    batch = _ok(await post(c, f"{REQUESTS}/{root}/revise", batch_body(order, ["emp"]), who="hr"))
    child = batch["id"]
    path = f"/v1/approval-requests/{child}/decision"
    payload = {
        "decision": "approve",
        "reason": "确认本批席位分配",
        "plan_hash": batch["plan_hash"],
        "operation_id": str(uuid4()),
        "gate_id": "procurement",
    }
    signer = auth("lead")
    _ok(await c["client"].post(path, json=payload, headers=signer))
    await c["jobs"].run(child)
    assert (await _get(c, f"/v1/approval-requests/{child}"))["status"] == "succeeded"
    _ok(await _close(c, root))

    async def jobs():
        async with c["service"].connection() as conn:
            return await (
                await conn.execute(
                    "SELECT * FROM background_jobs WHERE request_id=ANY(%s) ORDER BY request_id",
                    ([root, child],),
                )
            ).fetchall()

    before, jobs_before = await facts(c, root), await jobs()
    replay = _ok(await c["client"].post(path, json=payload, headers=signer))
    assert replay["id"] == child
    assert replay["manually_closed"] is True
    conflict = await c["client"].post(
        path, json={**payload, "operation_id": str(uuid4())}, headers=signer
    )
    _reject(conflict, 409)
    unchanged = await facts(c, root) == before and await jobs() == jobs_before
    assert unchanged, "decision retries must not change requests, effects, audit, or jobs"
