"""Read-only handling of interrupted allocations on an existing paid order."""

import json
from asyncio import CancelledError, Event, create_task, current_task, gather, sleep, timeout
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from core.errors import ApprovalError
from core.tools.preview_auth import digest
from psycopg.types.json import Jsonb

from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p5_onboarding_integration import business_today
from tests.test_p7_completion_integration import post
from tests.test_p7_operations_integration import facts
from tests.test_p7_procurement_integration import decide, detail, drive, procurement, quote, submit
from tests.test_t14_paid_allocation_integration import batch_body, paid_stock

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration
RECONCILIATION = "procurement_existing_effects_require_original_reconciliation"
STOPPED = "procurement_allocation_outcome_unknown"


async def binding_writes(c, key):
    async with c["service"].connection() as conn:
        return await (
            await conn.execute(
                "SELECT id,replayed,status_code FROM mockcorp_oplog WHERE tenant=%s "
                "AND operation='money.bind_seat' AND NOT dry_run "
                "AND idempotency_key=%s ORDER BY id",
                (c["tenant"], key),
            )
        ).fetchall()


@pytest.mark.parametrize("interruption", ["committed_before_drop", "dropped_before_commit"])
async def test_interrupted_allocation_reserves_seat_for_recipient_without_resending(
    procurement, interruption
):
    c = procurement
    empty = await c["client"].get("/v1/procurement/available-licenses", headers=auth("hr"))
    assert empty.status_code == 200
    matches = empty.json() == {"items": [], "complete": True}
    assert matches, "Evidence comparison failed"
    root, order = await paid_stock(c, assigned=["emp"])
    today = business_today()
    person = await c["client"].put(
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
    revision = f"/v1/procurement/requests/{root}"
    created = await post(c, revision + "/revise", batch_body(order, ["peer"]), who="hr")
    assert created.is_success
    batch = created.json()
    batch_id = batch["id"]
    approved = await decide(c, batch_id, batch["plan_hash"], "procurement", "lead")
    assert approved.is_success
    before = await facts(c, root)
    sent = []
    lost = []
    committed = interruption == "committed_before_drop"

    async def on_request(request):
        if request.method == "POST" and request.url.path == "/v1/money/seats":
            sent.append(request.headers["Idempotency-Key"])
            if not committed and len(sent) == 1:
                lost.append(True)
                raise httpx.ReadTimeout("dropped before supplier commit", request=request)

    async def on_response(response):
        if committed and response.request.url.path == "/v1/money/seats" and not lost:
            assert response.status_code == 201
            lost.append(True)
            raise httpx.ReadTimeout("response lost after supplier commit", request=response.request)

    hooks = c["provider"].event_hooks
    hooks["request"].append(on_request)
    hooks["response"].append(on_response)
    try:
        await c["jobs"].run(batch_id)
        child = await detail(c, batch_id, "hr")
        assert lost == [True], "supplier interruption was not exercised"
        [step] = [e for e in child["execution"]["steps"] if e["operation"] == "money.bind_seat"]
        matches = (child["status"], step["outcome_unknown"], step["attempts"], len(sent)) == (
            "blocked",
            True,
            1,
            1,
        )
        assert matches, "Evidence comparison failed"
        matches = child["waiting_reason"] == STOPPED
        assert matches, "Evidence comparison failed"
        matches = step["key"] == sent[0]
        assert matches, "Evidence comparison failed"
        writes = await binding_writes(c, sent[0])
        matches = len(writes) == int(committed)
        assert matches, "Evidence comparison failed"
        if committed:
            matches = writes[0]["status_code"] == 201 and writes[0]["replayed"] is False
            assert matches, "Evidence comparison failed"
        after = await facts(c, root)
        matches = len(after["supplier"]["seats"]) == 1 + int(committed)
        assert matches, "Evidence comparison failed"
        for field in ("orders", "balance_cents"):
            matches = after["supplier"][field] == before["supplier"][field]
            assert matches, "Evidence comparison failed"
        matches = after["ledger"] == before["ledger"]
        assert matches, "Evidence comparison failed"

        await c["jobs"].run(batch_id)
        again = await detail(c, batch_id, "hr")
        matches = again["status"] == "blocked" and again["execution"] == child["execution"]
        assert matches, "Evidence comparison failed"
        matches = sent == [step["key"]] and await binding_writes(c, sent[0]) == writes
        assert matches, "Evidence comparison failed"
        async with c["service"].connection() as conn:
            job = await (
                await conn.execute(
                    "SELECT status,last_error FROM background_jobs WHERE request_id=%s", (batch_id,)
                )
            ).fetchone()
        matches = job == {"status": "blocked", "last_error": STOPPED}
        assert matches, "Evidence comparison failed"

        before_reads = await facts(c, root)
        for _ in range(3):
            view = await detail(c, root, "hr")
            result = view["procurement_result"]
            assert (
                result["status"],
                result["expected_seats"],
                result["delivered_seats"],
                result["pending_verification_seats"],
                result["pending_seats"],
            ) == ("needs_reconciliation", 3, 1, 1, 1)
            matches = result["pending_verification"] == [
                {
                    "person_id": "peer",
                    "display_name": "小陈",
                    "batch_request_id": batch_id,
                    "step_id": step["step_id"],
                    "item_id": "ci-seat",
                    "order_id": order,
                }
            ]
            assert matches, "Evidence comparison failed"
            assert view["allocation_scope"] == {
                "available": False,
                "reason": RECONCILIATION,
            }
            assert view["can_check_allocation"] is True
            matches = await facts(c, root) == before_reads
            assert matches, "Evidence comparison failed"
            matches = await binding_writes(c, sent[0]) == writes
            assert matches, "Evidence comparison failed"

        for action in ("allocation-preview", "revise"):
            response = await post(c, f"{revision}/{action}", batch_body(order, ["lead"]), who="hr")
            matches = response.status_code == 409 and response.json()["detail"] == RECONCILIATION
            assert matches, "Evidence comparison failed"
            matches = await facts(c, root) == before_reads
            assert matches, "Evidence comparison failed"

        available = await c["client"].get("/v1/procurement/available-licenses", headers=auth("hr"))
        assert available.status_code == 200
        [license] = [item for item in available.json()["items"] if item["order_id"] == order]
        assert license["available"] == 1
        for people, reason in (
            (["lead", "hr"], "procurement_reuse_license_capacity_changed"),
            (["peer"], RECONCILIATION),
        ):
            body = batch_body(order, people)
            del body["allocation_order_id"]
            response = await post(c, "/v1/procurement/requests", body, who="hr")
            matches = (response.status_code, response.json().get("detail")) == (409, reason)
            assert matches, "Evidence comparison failed"
            matches = await facts(c, root) == before_reads
            assert matches, "Evidence comparison failed"
        matches = sent == [step["key"]] and await binding_writes(c, sent[0]) == writes
        assert matches, "Evidence comparison failed"
    finally:
        hooks["request"].remove(on_request)
        hooks["response"].remove(on_response)


UNAVAILABLE = "procurement_allocation_verification_unavailable"
NOT_COMMITTED = "procurement_allocation_verified_not_committed"
RECEIPTS_PATH = "/v1/execution-receipts"


async def confirm_peer(c):
    today = business_today()
    response = await c["client"].put(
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
    assert response.is_success


async def interrupted_batch(c, interruption, *, who="hr", high=False, stock=None):
    recipient = "peer" if who == "hr" else who
    if high or who != "hr":
        item = "design-seat" if high else "ci-seat"
        purchase = await submit(
            c,
            [(item, 3)],
            who=who,
            expected=779700 if high else 16500,
            assignee_ids=["emp"] if high else [],
        )
        assert purchase.is_success
        original = purchase.json()
        root = original["id"]
        gates = {"procurement": "lead", "finance": "finance"}
        for gate in original["gates"]:
            name = gate["gate_id"]
            assert (await decide(c, root, original["plan_hash"], name, gates[name])).is_success
            await c["jobs"].run(root)
        [order] = (await detail(c, root, who))["procurement_result"]["orders"]
    else:
        root, order = stock or await paid_stock(c, assigned=["emp"])
    await confirm_peer(c)
    body = batch_body(order, [recipient])
    if high:
        body["lines"][0]["item_id"] = "design-seat"
    response = await post(c, f"/v1/procurement/requests/{root}/revise", body, who=who)
    assert response.is_success
    batch = response.json()
    batch_id = batch["id"]
    assert (await decide(c, batch_id, batch["plan_hash"], "procurement", "lead")).is_success
    if high:
        await c["jobs"].run(batch_id)
        approved = await decide(c, batch_id, batch["plan_hash"], "finance", "finance")
        assert approved.is_success
    sent = []

    async def capture(request):
        if request.method != "POST" or request.url.path != "/v1/money/seats":
            return
        sent.append(request)
        if interruption == "crash":
            raise CancelledError
        if interruption == "before":
            raise httpx.ReadTimeout("request delayed before commit", request=request)

    async def lose_response(response):
        if interruption == "after" and response.request.url.path == "/v1/money/seats":
            assert response.status_code == 201
            raise httpx.ReadTimeout("response lost after commit", request=response.request)

    hooks = c["provider"].event_hooks
    hooks["request"].append(capture)
    hooks["response"].append(lose_response)
    try:
        if interruption == "crash":
            with pytest.raises(CancelledError):
                await c["jobs"].run(batch_id)
        else:
            await c["jobs"].run(batch_id)
    finally:
        hooks["request"].remove(capture)
        hooks["response"].remove(lose_response)
    [original] = sent
    view = await detail(c, root, who)
    [pending] = view["procurement_result"]["pending_verification"]
    assert pending["batch_request_id"] == batch_id
    assert pending["person_id"] == recipient
    if who == "hr":
        assert pending["display_name"] == "小陈"
    return root, order, batch_id, pending["step_id"], original


async def allocation_check(c, root, who="hr"):
    return await c["client"].post(
        f"/v1/procurement/requests/{root}/allocation-check", headers=auth(who)
    )


def verify_checked(response, batch, step, outcome, delivered, pending):
    assert response.status_code == 200
    view = response.json()
    assert view["verification"] == {
        "outcome": outcome,
        "batch_request_id": batch,
        "checked_steps": [step],
    }
    result = view["procurement_result"]
    assert (result["delivered_seats"], result["pending_seats"]) == (delivered, pending)
    assert not result.get("pending_verification")
    assert not result.get("pending_verification_seats")
    assert view["allocation_scope"]["available"] is True
    return view


def assert_finances_unchanged(before, after):
    matches = after["ledger"] == before["ledger"]
    assert matches, "Evidence comparison failed"
    for field in ("orders", "balance_cents"):
        matches = after["supplier"][field] == before["supplier"][field]
        assert matches, "Evidence comparison failed"


async def test_allocation_check_unavailable_keeps_seat_pending_without_resending(procurement):
    c = procurement
    root, _, batch, _, original = await interrupted_batch(c, "after")
    key = original.headers["Idempotency-Key"]
    before = await facts(c, batch)
    writes = await binding_writes(c, key)
    calls = []

    async def unavailable(request):
        if request.url.path in (RECEIPTS_PATH, "/v1/money/seats"):
            calls.append(request.url.path)
        if request.url.path == RECEIPTS_PATH:
            raise httpx.ReadTimeout("supplier receipt read timed out", request=request)

    c["provider"].event_hooks["request"].append(unavailable)
    try:
        for _ in range(2):
            response = await allocation_check(c, root)
            assert response.status_code == 503
            matches = response.json()["detail"] == UNAVAILABLE
            assert matches, "Evidence comparison failed"
            result = (await detail(c, root, "hr"))["procurement_result"]
            assert (
                result["delivered_seats"],
                result["pending_verification_seats"],
                result["pending_seats"],
            ) == (1, 1, 1)
            assert result["pending_verification"][0]["display_name"] == "小陈"
            [entry] = (await detail(c, batch, "hr"))["execution"]["steps"]
            assert entry["outcome_unknown"] is True
    finally:
        c["provider"].event_hooks["request"].remove(unavailable)
    assert calls == [RECEIPTS_PATH, RECEIPTS_PATH]
    matches = await facts(c, batch) == before
    assert matches, "Evidence comparison failed"
    matches = await binding_writes(c, key) == writes
    assert matches, "Evidence comparison failed"


async def history(c, request_id):
    async with c["service"].connection() as conn:
        return await (
            await conn.execute(
                "SELECT journal,last_error,background_jobs.status AS job_status "
                "FROM execution_runs JOIN background_jobs USING (request_id) WHERE request_id=%s",
                (request_id,),
            )
        ).fetchone()


def assert_settlement(view, child, before, after, step, order, who, outcome):
    matches = child["execution"] == before["journal"] == after["journal"]
    assert matches, "Evidence comparison failed"
    [entry] = after["journal"]["steps"]
    matches = entry["outcome_unknown"] and entry["attempts"] == 1
    assert matches, "Evidence comparison failed"
    for projection in (view, child):
        matches = projection["procurement_result"]["unknown_steps"] == []
        assert matches, "Evidence comparison failed"
        assert projection["business"]["payments"]["has_unknown"] is False
    [event] = [e for e in after["events"] if e["event_key"] == f"allocation_check:{step}"]
    delivered = outcome == "verified_delivered"
    matches = event["status"] == outcome
    assert matches, "Evidence comparison failed"
    matches = event["summary"] == {
        "step_id": step,
        "receipt_key": entry["key"],
        "order_id": order,
        "item_id": "ci-seat",
        "verified_by": who,
        **({"seat_id": child["procurement_result"]["seat_ids"][0]} if delivered else {}),
    }
    assert matches, "Evidence comparison failed"
    matches = (after["job_status"], after["last_error"]) == (
        "completed",
        None if delivered else NOT_COMMITTED,
    )
    assert matches, "Evidence comparison failed"


@pytest.mark.parametrize("who", ["hr", "emp"])
async def test_allocation_check_verified_succeeded_promotes_only_recipients_seat(procurement, who):
    c = procurement
    root, order, batch, step, original = await interrupted_batch(c, "after", who=who)
    key = original.headers["Idempotency-Key"]
    before = {**await facts(c, batch), **await history(c, batch)}
    writes = await binding_writes(c, key)
    matches = len(writes) == 1
    assert matches, "Evidence comparison failed"
    previous = int(who == "hr")
    for _ in range(2):
        assert (await detail(c, root, who))["procurement_result"]["delivered_seats"] == previous
    view = verify_checked(
        await allocation_check(c, root, who),
        batch,
        step,
        "verified_delivered",
        previous + 1,
        2 - previous,
    )
    matches = {d["person_id"] for d in view["procurement_result"]["deliveries"]} == (
        {"emp", "peer"} if who == "hr" else {"emp"}
    )
    assert matches, "Evidence comparison failed"
    child = await detail(c, batch, who)
    assert (child["status"], child["current_gate"]) == ("succeeded", None)
    after = {**await facts(c, batch), **await history(c, batch)}
    assert_settlement(view, child, before, after, step, order, who, "verified_delivered")
    assert_finances_unchanged(before, after)
    matches = after["supplier"] == before["supplier"] and after["receipts"] == before["receipts"]
    assert matches, "Evidence comparison failed"
    matches = {g["status"] for g in after["gates"]} == {"completed"}
    assert matches, "Evidence comparison failed"
    matches = after["events"] != before["events"] and after["audit"] != before["audit"]
    assert matches, "Evidence comparison failed"
    again = await allocation_check(c, root, who)
    assert again.status_code == 200
    matches = again.json()["verification"] == {
        "outcome": "no_pending_verification",
        "checked_steps": [],
    }
    assert matches, "Evidence comparison failed"
    await c["jobs"].run(batch)
    matches = {**await facts(c, batch), **await history(c, batch)} == after
    assert matches, "Evidence comparison failed"
    matches = await binding_writes(c, key) == writes
    assert matches, "Evidence comparison failed"


@pytest.mark.parametrize("who", ["hr", "emp"])
async def test_allocation_check_verified_missing_fences_late_write_and_restores_entry(
    procurement, who
):
    c = procurement
    root, order, batch, step, original = await interrupted_batch(c, "before", who=who)
    key = original.headers["Idempotency-Key"]
    before = {**await facts(c, batch), **await history(c, batch)}
    previous = int(who == "hr")
    view = verify_checked(
        await allocation_check(c, root, who),
        batch,
        step,
        "verified_not_committed",
        previous,
        3 - previous,
    )
    assert view["allocation_scope"] == {"available": True, "order_id": order, "item_id": "ci-seat"}
    after = {**await facts(c, batch), **await history(c, batch)}
    matches = after["supplier"] == before["supplier"] and after["receipts"] == before["receipts"]
    assert matches, "Evidence comparison failed"
    matches = after["ledger"] == before["ledger"]
    assert matches, "Evidence comparison failed"
    matches = await binding_writes(c, key) == []
    assert matches, "Evidence comparison failed"
    matches = all(g["revoked_at"] and g["status"] == "blocked" for g in after["gates"])
    assert matches, "Evidence comparison failed"
    matches = after["events"] != before["events"] and after["audit"] != before["audit"]
    assert matches, "Evidence comparison failed"
    child = await detail(c, batch, who)
    assert child["status"] == "blocked"
    assert_settlement(view, child, before, after, step, order, who, "verified_not_committed")
    await c["jobs"].run(batch)
    late = await c["provider"].send(original)
    matches = late.status_code == 403 and late.json()["detail"] == "stage_authorization_inactive"
    assert matches, "Evidence comparison failed"
    matches = {**await facts(c, batch), **await history(c, batch)} == after
    assert matches, "Evidence comparison failed"
    if who == "emp":
        return
    stock_response = await c["client"].get("/v1/procurement/available-licenses", headers=auth("hr"))
    assert stock_response.status_code == 200
    [license] = [item for item in stock_response.json()["items"] if item["order_id"] == order]
    assert license["available"] == 2
    response = await post(
        c, f"/v1/procurement/requests/{root}/revise", batch_body(order, ["peer"]), who="hr"
    )
    assert response.is_success
    new = response.json()
    assert (await decide(c, new["id"], new["plan_hash"], "procurement", "lead")).is_success
    await c["jobs"].run(new["id"])
    assert (await detail(c, new["id"], "hr"))["status"] == "succeeded"
    result = (await detail(c, root, "hr"))["procurement_result"]
    matches = {d["person_id"] for d in result["deliveries"]} == {"emp", "peer"}
    assert matches, "Evidence comparison failed"
    assert result["pending_seats"] == 1 and not result.get("pending_verification")
    assert await available(c, order) == 1
    checked_again = await allocation_check(c, root)
    assert checked_again.is_success
    matches = checked_again.json()["verification"] == {
        "outcome": "no_pending_verification",
        "checked_steps": [],
    }
    assert matches, "Evidence comparison failed"
    delivered = await facts(c, batch)
    assert_finances_unchanged(before, delivered)
    old_keys = {r["key"] for r in before["receipts"]}
    [receipt] = [r for r in delivered["receipts"] if r["key"] not in old_keys]
    matches = receipt["key"] != key and receipt["status_code"] == 201
    assert matches, "Evidence comparison failed"
    matches = receipt["response"]["operation"] == "money.bind_seat"
    assert matches, "Evidence comparison failed"


async def test_allocation_check_post_fence_recheck_captures_commit_before_fence(procurement):
    c = procurement
    root, _, batch, step, original = await interrupted_batch(c, "crash")
    key = original.headers["Idempotency-Key"]
    before = await facts(c, batch)
    matches = await binding_writes(c, key) == []
    assert matches, "Evidence comparison failed"
    observations = []

    async def deliver_in_flight(response):
        if response.request.url.path != RECEIPTS_PATH:
            return
        await response.aread()
        assert response.status_code == 200
        observations.append(response.json()["status"])
        [gate] = (await facts(c, batch))["gates"]
        if observations == ["missing"]:
            matches = gate["revoked_at"] is None
            assert matches, "Evidence comparison failed"
            landed = await c["provider"].send(original)
            assert landed.status_code == 201
        else:
            matches = gate["revoked_at"] is not None
            assert matches, "Evidence comparison failed"

    c["provider"].event_hooks["response"].append(deliver_in_flight)
    try:
        verify_checked(await allocation_check(c, root), batch, step, "verified_delivered", 2, 1)
    finally:
        c["provider"].event_hooks["response"].remove(deliver_in_flight)
    assert observations == ["missing", "committed"]
    matches = len(await binding_writes(c, key)) == 1
    assert matches, "Evidence comparison failed"
    assert_finances_unchanged(before, await facts(c, batch))


async def test_allocation_check_enforces_read_authorization(procurement):
    c = procurement
    root, _, batch, _, original = await interrupted_batch(c, "after")
    key = original.headers["Idempotency-Key"]
    before = {**await facts(c, batch), **await history(c, batch)}
    writes = await binding_writes(c, key)
    calls = []

    async def track(request):
        calls.append(request.url.path)

    c["provider"].event_hooks["request"].append(track)
    try:
        for who in ("lead", "finance"):
            for request_id in (root, batch):
                assert (await detail(c, request_id, who))["id"] == request_id
                response = await allocation_check(c, request_id, who=who)
                assert response.status_code == 403
        for who in ("peer", "other"):
            for request_id in (root, batch, str(uuid4())):
                response = await allocation_check(c, request_id, who=who)
                matches = (response.status_code, response.json()) == (
                    404,
                    {"detail": "approval_not_found"},
                )
                assert matches, "Evidence comparison failed"
    finally:
        c["provider"].event_hooks["request"].remove(track)
    assert calls == []
    matches = {**await facts(c, batch), **await history(c, batch)} == before
    assert matches, "Evidence comparison failed"
    matches = await binding_writes(c, key) == writes
    assert matches, "Evidence comparison failed"
    verify_checked(
        await allocation_check(c, root, who="security"),
        batch,
        before["journal"]["steps"][0]["step_id"],
        "verified_delivered",
        2,
        1,
    )


async def wait_for_blocked(conn, fragment=None, *, relation=None):
    async with timeout(10):
        while True:
            await conn.execute("SELECT pg_stat_clear_snapshot()")
            found = await (
                await conn.execute(
                    "SELECT 1 FROM pg_locks l JOIN pg_stat_activity a ON a.pid=l.pid "
                    "WHERE NOT l.granted AND a.datname=current_database() "
                    "AND (a.query LIKE %s OR l.relation=%s::regclass)",
                    (f"%{fragment}%" if fragment else None, relation),
                )
            ).fetchone()
            if found:
                return
            await sleep(0.02)


async def test_allocation_check_rechecks_authority_after_lock_wait(procurement):
    c = procurement
    root, _, batch, _, _ = await interrupted_batch(c, "after")
    before = {**await facts(c, batch), **await history(c, batch)}
    received = Event()

    async def observe_policy(response):
        # Real OPA response during the initial view; the held advisory lock prevents settlement.
        received.set()

    hooks = c["policy"]._client.event_hooks["response"]
    hooks.append(observe_policy)
    try:
        async with timeout(15), c["service"].session(batch) as (conn, _):
            task = create_task(allocation_check(c, root))
            await received.wait()
            # The service polls pg_try_advisory_lock rather than blocking in PostgreSQL.
            while True:
                waiting = await (
                    await conn.execute(
                        "SELECT 1 FROM pg_stat_activity WHERE datname=current_database() "
                        "AND pid<>pg_backend_pid() AND query LIKE 'SELECT pg_try_advisory_lock%'"
                    )
                ).fetchone()
                if waiting:
                    break
                await sleep(0.02)
            await conn.execute(
                "UPDATE org_members SET active=false WHERE tenant=%s AND id='hr'", (c["tenant"],)
            )
        response = await task
    finally:
        hooks.remove(observe_policy)
    matches = (response.status_code, response.json()) == (403, {"detail": "subject_inactive"})
    assert matches, "Evidence comparison failed"
    matches = {**await facts(c, batch), **await history(c, batch)} == before
    assert matches, "Evidence comparison failed"


@pytest.mark.parametrize("interruption", ["before", "after"])
async def test_allocation_check_rechecks_authority_after_provider_read(procurement, interruption):
    c = procurement
    root, _, batch, _, _ = await interrupted_batch(c, interruption)
    before = {**await facts(c, batch), **await history(c, batch)}
    calls = []

    async def disable_caller(response):
        if response.request.url.path != RECEIPTS_PATH:
            return
        calls.append(response.status_code)
        settings = c["holder"][0]
        c["holder"][0] = settings.model_copy(
            update={"auth_credentials": [i for i in settings.auth_credentials if i.user_id != "hr"]}
        )

    hooks = c["provider"].event_hooks["response"]
    hooks.append(disable_caller)
    try:
        response = await allocation_check(c, root)
        assert response.status_code == 403
    finally:
        hooks.remove(disable_caller)
    assert calls == [200]
    matches = {**await facts(c, batch), **await history(c, batch)} == before
    assert matches, "Evidence comparison failed"


@pytest.mark.parametrize("interruption", ["before", "after"])
async def test_r19_allocation_check_rechecks_parent_action_after_provider_read(
    procurement, interruption
):
    c = procurement
    root, _, batch, _, _ = await interrupted_batch(c, interruption)
    assert root != batch
    before = {**await facts(c, batch), **await history(c, batch)}
    calls = []
    policy_inputs = {}
    policy_replies = {}
    module = f"/v1/policies/t15-revoke-{uuid4().hex}"
    rule = f"""package caseflow.authz
import rego.v1
_hard_deny if {{
    input.action == "approval.create"
    input.resource.type == "approval_request"
    input.resource.id == {json.dumps(root)}
    input.user.tenant == {json.dumps(c["tenant"])}
    input.user.id == "hr"
}}
"""

    async def observe_policy_request(request):
        if calls:
            policy_inputs[request] = json.loads(request.content)["input"]

    async def observe_policy_reply(response):
        if response.request in policy_inputs:
            await response.aread()
            policy_replies[response.request] = (response.status_code, response.json()["result"])

    supplier_hooks = c["provider"].event_hooks["response"]
    policy_hooks = c["policy"]._client.event_hooks
    async with httpx.AsyncClient(base_url=c["holder"][0].opa_url, trust_env=False) as opa:
        installed = False

        async def revoke_parent(response):
            nonlocal installed
            if response.request.url.path == RECEIPTS_PATH:
                calls.append(response.status_code)
                if not installed:
                    changed = await opa.put(
                        module, content=rule, headers={"Content-Type": "text/plain"}
                    )
                    assert changed.status_code == 200
                    installed = True

        supplier_hooks.append(revoke_parent)
        policy_hooks["request"].append(observe_policy_request)
        policy_hooks["response"].append(observe_policy_reply)
        try:
            response = await allocation_check(c, root)
        finally:
            supplier_hooks.remove(revoke_parent)
            policy_hooks["request"].remove(observe_policy_request)
            policy_hooks["response"].remove(observe_policy_reply)
            # The original modules are untouched; remove only this test's added rule.
            removed = await opa.delete(module)
            assert removed.status_code == 200 or (not installed and removed.status_code == 404)

    assert calls == [200] and installed
    [(request, query)] = [
        (request, query)
        for request, query in policy_inputs.items()
        if query["action"] == "approval.create" and query["resource"].get("id") == root
    ]
    user = query["user"]
    assert (user["id"], user["role"], user["department_id"]) == (
        "hr",
        "hr",
        c["subjects"]["hr"].department_id,
    )
    assert user.get("active", True) is True
    status, decision = policy_replies[request]
    assert status == 200 and decision["allow"] is False
    assert response.status_code == 403
    assert response.json()["detail"] != "subject_inactive"
    after = {**await facts(c, batch), **await history(c, batch)}
    matches = after == before
    assert matches, "Evidence comparison failed"
    matches = bool(after["gates"]) and all(gate["revoked_at"] is None for gate in after["gates"])
    assert matches, "Evidence comparison failed"
    matches = not any(
        event["event_key"].startswith("allocation_check:") for event in after["events"]
    )
    assert matches, "Evidence comparison failed"


@pytest.mark.parametrize("branch", ["no-pending", "final"])
async def test_allocation_check_rechecks_authority_during_view(procurement, branch):
    c = procurement
    who = "emp" if branch == "no-pending" else "hr"
    if branch == "no-pending":
        submitted = await submit(c, [("ci-seat", 1)], who=who, expected=5500)
        assert submitted.is_success
        root = target = submitted.json()["id"]
        before = await facts(c, target)
    else:
        root, _, target, _, original = await interrupted_batch(c, "after")
        key = original.headers["Idempotency-Key"]
        writes = await binding_writes(c, key)
        before = {**await facts(c, target), **await history(c, target)}

    revoked = False

    async def revoke_during_policy_read(response):
        nonlocal revoked
        if revoked:
            return
        if branch == "final" and (await history(c, target))["job_status"] != "completed":
            return
        settings = c["holder"][0]
        c["holder"][0] = settings.model_copy(
            update={"auth_credentials": [i for i in settings.auth_credentials if i.user_id != who]}
        )
        revoked = True

    hooks = c["policy"]._client.event_hooks["response"]
    hooks.append(revoke_during_policy_read)
    try:
        response = await allocation_check(c, root, who)
    finally:
        hooks.remove(revoke_during_policy_read)
    assert revoked
    matches = (response.status_code, response.json()) == (403, {"detail": "subject_inactive"})
    assert matches, "Evidence comparison failed"
    after = await facts(c, target)
    if branch == "no-pending":
        matches = after == before
        assert matches, "Evidence comparison failed"
    else:
        after.update(await history(c, target))
        matches = after["job_status"] == "completed" and after["journal"] == before["journal"]
        assert matches, "Evidence comparison failed"
        matches = (
            after["supplier"] == before["supplier"] and after["receipts"] == before["receipts"]
        )
        assert matches, "Evidence comparison failed"
        matches = await binding_writes(c, key) == writes
        assert matches, "Evidence comparison failed"


@pytest.mark.parametrize("loss", ["scope", "credentials"])
async def test_root_view_does_not_publish_detail_after_read_access_loss(procurement, loss):
    c = procurement
    root, _, batch, _, _ = await interrupted_batch(c, "crash")
    who = "security"
    assert (await detail(c, root, who))["id"] == root
    before = {**await facts(c, batch), **await history(c, batch)}
    audit = await allocation_audit(c)
    async with c["service"].connection() as conn, conn.transaction():
        await conn.execute(
            "SELECT id FROM org_departments WHERE tenant=%s AND id='front' FOR UPDATE",
            (c["tenant"],),
        )
        task = create_task(allocation_check(c, root, who))
        await wait_for_blocked(conn, "org_departments WHERE tenant=")
        if loss == "scope":
            await conn.execute(
                "UPDATE org_departments SET active=false WHERE tenant=%s AND id='front'",
                (c["tenant"],),
            )
        else:
            settings = c["holder"][0]
            c["holder"][0] = settings.model_copy(
                update={
                    "auth_credentials": [i for i in settings.auth_credentials if i.user_id != who]
                }
            )
    response = await task
    expected = (404, "approval_not_found") if loss == "scope" else (403, "subject_inactive")
    matches = (response.status_code, response.json()["detail"]) == expected
    assert matches, "Evidence comparison failed"
    matches = {**await facts(c, batch), **await history(c, batch)} == before
    assert matches, "Evidence comparison failed"
    matches = await allocation_audit(c) == audit
    assert matches, "Evidence comparison failed"


async def test_approved_independent_reuse_cannot_consume_reserved_capacity(procurement):
    c = procurement
    stock = await paid_stock(c, assigned=["emp"])
    root, order = stock
    body = batch_body(order, ["lead", "hr"])
    del body["allocation_order_id"]
    created = await post(c, "/v1/procurement/requests", body, who="hr")
    assert created.is_success
    independent = created.json()
    request_id = independent["id"]
    approval = await decide(c, request_id, independent["plan_hash"], "procurement", "lead")
    assert approval.is_success
    _, _, batch, _, original = await interrupted_batch(c, "before", stock=stock)
    before = await facts(c, root)
    await c["jobs"].run(request_id)
    view = await detail(c, request_id, "hr")
    assert view["status"] == "blocked"
    assert view["waiting_reason"] == "procurement_reuse_license_capacity_changed"
    after = await facts(c, root)
    assert_finances_unchanged(before, after)
    matches = after["supplier"] == before["supplier"] and after["receipts"] == before["receipts"]
    assert matches, "Evidence comparison failed"
    matches = await binding_writes(c, original.headers["Idempotency-Key"]) == []
    assert matches, "Evidence comparison failed"
    matches = (await history(c, batch))["last_error"] == STOPPED
    assert matches, "Evidence comparison failed"


async def test_cross_department_order_does_not_disclose_reservation(procurement):
    c = procurement
    _, order, _, _, _ = await interrupted_batch(c, "before")
    body = batch_body(order, ["peer"])
    del body["allocation_order_id"]
    reserved = await post(c, "/v1/procurement/requests", body, who="hr")
    matches = (reserved.status_code, reserved.json().get("detail")) == (409, RECONCILIATION)
    assert matches, "Evidence comparison failed"
    # Move ownership while leaving the original reservation and front-department caller intact.
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE mockcorp_asset_metadata SET department_id='back' WHERE tenant=%s "
            "AND system='money' AND resource_id=%s",
            (c["tenant"], order),
        )
    foreign = await post(c, "/v1/procurement/requests", body, who="hr")
    matches = (foreign.status_code, foreign.json().get("detail")) == (
        409,
        "procurement_reuse_license_unqualified",
    )
    assert matches, "Evidence comparison failed"


@pytest.mark.parametrize("regular_first", [False, True])
async def test_concurrent_workers_cannot_steal_last_reserved_seat(procurement, regular_first):
    c = procurement
    root, order = await paid_stock(c, quantity=2, assigned=["emp"])

    async def approved(person, allocation=False):
        body = batch_body(order, [person])
        path = "/v1/procurement/requests"
        if allocation:
            path += f"/{root}/revise"
        else:
            del body["allocation_order_id"]
        created = await post(c, path, body, who="hr")
        assert created.is_success
        request = created.json()
        decision = await decide(c, request["id"], request["plan_hash"], "procurement", "lead")
        assert decision.is_success
        return request["id"]

    peer = await approved("peer", allocation=not regular_first)
    other = await approved("lead")
    before = await facts(c, root)
    peer_sending, other_finished, other_authorized = Event(), Event(), Event()
    sent = []
    owners = {}

    async def synchronize_policy(response):
        if json.loads(response.request.content)["input"].get("action") != "money.bind_seat":
            return
        if owners.get(current_task()) == other:
            other_authorized.set()
            await peer_sending.wait()
        elif owners.get(current_task()) == peer:
            await other_authorized.wait()

    async def interrupt(request):
        if request.method != "POST" or request.url.path != "/v1/money/seats":
            return
        sent.append(request.headers["Idempotency-Key"])
        if len(sent) == 1:
            peer_sending.set()
            await other_finished.wait()
            if regular_first:
                raise CancelledError
            raise httpx.ReadTimeout("interrupted before supplier commit", request=request)

    async def run_other():
        owners[current_task()] = other
        try:
            await c["jobs"].run(other)
        finally:
            other_finished.set()

    async def run_peer():
        owners[current_task()] = peer
        if regular_first:
            with pytest.raises(CancelledError):
                await c["jobs"].run(peer)
        else:
            await c["jobs"].run(peer)

    hooks = c["provider"].event_hooks["request"]
    policy_hooks = c["policy"]._client.event_hooks["response"]
    hooks.append(interrupt)
    policy_hooks.append(synchronize_policy)
    try:
        async with timeout(15):
            await gather(run_peer(), run_other())
    finally:
        hooks.remove(interrupt)
        policy_hooks.remove(synchronize_policy)
    [key] = sent
    [reserved] = (await history(c, peer))["journal"]["steps"]
    matches = (reserved["key"], reserved["outcome_unknown"], reserved["attempts"]) == (key, True, 1)
    assert matches, "Evidence comparison failed"
    loser = await detail(c, other, "hr")
    assert loser["status"] == "blocked"
    assert loser["waiting_reason"] == "procurement_reuse_license_capacity_changed"
    [rejected] = loser["execution"]["steps"]
    matches = rejected["attempts"] == 0 and not rejected.get("outcome_unknown")
    assert matches, "Evidence comparison failed"
    after = await facts(c, root)
    assert_finances_unchanged(before, after)
    matches = after["supplier"]["seats"] == before["supplier"]["seats"]
    assert matches, "Evidence comparison failed"
    matches = after["receipts"] == before["receipts"]
    assert matches, "Evidence comparison failed"
    matches = await binding_writes(c, key) == []
    assert matches, "Evidence comparison failed"
    matches = await binding_writes(c, rejected["key"]) == []
    assert matches, "Evidence comparison failed"


async def test_stale_predecessor_seat_does_not_hide_or_block_independent_check(procurement):
    c = procurement
    root, _, batch, step, original = await interrupted_batch(c, "after")
    [delivery] = (await detail(c, root, "hr"))["procurement_result"]["deliveries"]
    assert delivery["person_id"] == "emp"
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE mockcorp_state SET state=jsonb_set(state,ARRAY['seats',%s,'active'],'false') "
            "WHERE tenant=%s",
            (delivery["seat_id"], c["tenant"]),
        )
    before = await facts(c, batch)
    view = await detail(c, root, "hr")
    [pending] = view["procurement_result"]["pending_verification"]
    assert (pending["person_id"], pending["display_name"]) == ("peer", "小陈")
    assert view["procurement_result"]["pending_verification_seats"] == 1
    assert view["allocation_scope"]["available"] is False
    response = await allocation_check(c, root)
    assert response.is_success
    checked = response.json()
    assert checked["verification"] == {
        "outcome": "verified_delivered",
        "batch_request_id": batch,
        "checked_steps": [step],
    }
    assert checked["allocation_scope"]["available"] is False
    result = checked["procurement_result"]
    assert not result.get("pending_verification")
    matches = [(d["person_id"], d["receipt_key"]) for d in result["deliveries"]] == [
        ("peer", original.headers["Idempotency-Key"])
    ]
    assert matches, "Evidence comparison failed"
    after = await facts(c, batch)
    assert_finances_unchanged(before, after)
    matches = after["supplier"] == before["supplier"] and after["receipts"] == before["receipts"]
    assert matches, "Evidence comparison failed"


@pytest.mark.parametrize("field,value", [("fingerprint", "bad"), ("item", "wrong-item")])
async def test_bad_pending_bind_receipt_keeps_frozen_recipient_visible(procurement, field, value):
    c = procurement
    root, _, batch, _, original = await interrupted_batch(c, "after")
    key = original.headers["Idempotency-Key"]
    async with c["service"].connection() as conn:
        if field == "fingerprint":
            await conn.execute(
                "UPDATE mockcorp_receipts SET fingerprint=%s WHERE tenant=%s AND key=%s",
                (value, c["tenant"], key),
            )
        else:
            await conn.execute(
                "UPDATE mockcorp_receipts "
                "SET response=jsonb_set(response,'{result,item}',to_jsonb(%s::text)) "
                "WHERE tenant=%s AND key=%s",
                (value, c["tenant"], key),
            )
    before = {**await facts(c, batch), **await history(c, batch)}
    view = await detail(c, root, "hr")
    assert_unproven_pending(view, batch, delivered=1)
    response = await allocation_check(c, root)
    matches = (response.status_code, response.json().get("detail")) == (503, UNAVAILABLE)
    assert matches, "Evidence comparison failed"
    matches = {**await facts(c, batch), **await history(c, batch)} == before
    assert matches, "Evidence comparison failed"


def assert_unproven_pending(view, batch, *, delivered=None):
    result = view["procurement_result"]
    [pending] = result["pending_verification"]
    assert (pending["person_id"], pending["display_name"], pending["batch_request_id"]) == (
        "peer",
        "小陈",
        batch,
    )
    assert result["pending_verification_seats"] == 1 and "pending_seats" not in result
    if delivered is not None:
        assert result["delivered_seats"] == delivered
    assert view["allocation_scope"]["available"] is False


@pytest.mark.parametrize("fault", ["missing", "corrupt"])
async def test_unproven_original_order_still_lists_pending_recipient(procurement, fault):
    c = procurement
    root, _, batch, _, _ = await interrupted_batch(c, "after")
    [purchase] = [
        e
        for e in (await detail(c, root, "hr"))["execution"]["steps"]
        if e["operation"] == "money.create_order"
    ]
    async with c["service"].connection() as conn:
        await conn.execute(
            (
                "DELETE FROM mockcorp_receipts"
                if fault == "missing"
                else "UPDATE mockcorp_receipts SET fingerprint='bad'"
            )
            + " WHERE tenant=%s AND key=%s",
            (c["tenant"], purchase["key"]),
        )
    before = {**await facts(c, batch), **await history(c, batch)}
    assert_unproven_pending(await detail(c, root, "hr"), batch, delivered=0)
    response = await allocation_check(c, root)
    matches = (response.status_code, response.json().get("detail")) == (503, UNAVAILABLE)
    assert matches, "Evidence comparison failed"
    matches = {**await facts(c, batch), **await history(c, batch)} == before
    assert matches, "Evidence comparison failed"


async def test_unattributable_frozen_recipient_is_not_no_pending_work(procurement):
    c = procurement
    root, _, batch, _, original = await interrupted_batch(c, "after")
    async with c["service"].connection() as conn:
        row = await (
            await conn.execute("SELECT snapshot FROM approval_requests WHERE id=%s", (batch,))
        ).fetchone()
        snapshot = row["snapshot"]
        [peer] = snapshot["procurement"]["assignments"]["ci-seat"]
        # Two frozen people claim the same supplier account, so it cannot be named safely.
        snapshot["procurement"]["assignments"]["ci-seat"].append({**peer, "person_id": "lead"})
        await conn.execute(
            "UPDATE approval_requests SET snapshot=%s,plan_hash=%s WHERE id=%s",
            (Jsonb(snapshot), digest(snapshot), batch),
        )
    before = {**await facts(c, batch), **await history(c, batch)}
    view = await detail(c, root, "hr")
    result = view["procurement_result"]
    assert not result.get("pending_verification") and "pending_seats" not in result
    assert view["allocation_scope"]["available"] is False
    response = await allocation_check(c, root)
    matches = (response.status_code, response.json()) == (503, {"detail": UNAVAILABLE})
    assert matches, "Evidence comparison failed"
    matches = {**await facts(c, batch), **await history(c, batch)} == before
    assert matches, "Evidence comparison failed"
    matches = len(await binding_writes(c, original.headers["Idempotency-Key"])) == 1
    assert matches, "Evidence comparison failed"


@pytest.mark.parametrize("settled", [False, True], ids=["unsettled", "settled"])
@pytest.mark.parametrize("fault", ["missing", "corrupt"])
async def test_active_seat_with_unproven_receipt_never_releases_reservation(
    procurement, settled, fault
):
    c = procurement
    root, _, batch, step, original = await interrupted_batch(c, "after")
    key = original.headers["Idempotency-Key"]
    if settled:
        verify_checked(await allocation_check(c, root), batch, step, "verified_delivered", 2, 1)
    initial = await facts(c, batch)
    [receipt] = [r for r in initial["receipts"] if r["key"] == key]
    seat_id = receipt["response"]["result"]["id"]
    async with c["service"].connection() as conn:
        changed = await conn.execute(
            (
                "DELETE FROM mockcorp_receipts"
                if fault == "missing"
                else "UPDATE mockcorp_receipts SET fingerprint='corrupt'"
            )
            + " WHERE tenant=%s AND key=%s",
            (c["tenant"], key),
        )
        assert changed.rowcount == 1
    before = {**await facts(c, batch), **await history(c, batch)}
    matches = before["supplier"]["seats"][seat_id]["active"] is True
    assert matches, "Evidence comparison failed"
    for _ in range(2):
        view = await detail(c, root, "hr")
        assert_unproven_pending(view, batch, delivered=1)
        matches = {d["person_id"] for d in view["procurement_result"]["deliveries"]} == {"emp"}
        assert matches, "Evidence comparison failed"
        response = await allocation_check(c, root)
        matches = (response.status_code, response.json()) == (503, {"detail": UNAVAILABLE})
        assert matches, "Evidence comparison failed"
    after = {**await facts(c, batch), **await history(c, batch)}
    matches = [
        e["status"] for e in after["events"] if e["event_key"].startswith("allocation_check:")
    ] == (["verified_delivered"] if settled else [])
    assert matches, "Evidence comparison failed"
    # A missing provider receipt may still fence the key, but must not settle it.
    for field in ("journal", "supplier", "receipts", "ledger", "job_status", "last_error"):
        matches = after[field] == before[field]
        assert matches, "Evidence comparison failed"
    matches = len(await binding_writes(c, key)) == 1
    assert matches, "Evidence comparison failed"


async def test_parent_order_receipt_lost_after_provider_read_refuses_settlement(procurement):
    c = procurement
    root, _, batch, step, original = await interrupted_batch(c, "after")
    [purchase] = [
        e
        for e in (await detail(c, root, "hr"))["execution"]["steps"]
        if e["operation"] == "money.create_order"
    ]
    before = {**await facts(c, batch), **await history(c, batch)}
    observed = []

    async def invalidate_order(response):
        if response.request.url.path != RECEIPTS_PATH:
            return
        await response.aread()
        observed.append(response.json()["status"])
        async with c["service"].connection() as conn:
            deleted = await conn.execute(
                "DELETE FROM mockcorp_receipts WHERE tenant=%s AND key=%s",
                (c["tenant"], purchase["key"]),
            )
            assert deleted.rowcount == 1

    hooks = c["provider"].event_hooks["response"]
    hooks.append(invalidate_order)
    try:
        response = await allocation_check(c, root)
    finally:
        hooks.remove(invalidate_order)
    assert observed == ["committed"]
    matches = (response.status_code, response.json()) == (503, {"detail": UNAVAILABLE})
    assert matches, "Evidence comparison failed"
    after = {**await facts(c, batch), **await history(c, batch)}
    matches = after == {
        **before,
        "receipts": [r for r in before["receipts"] if r["key"] != purchase["key"]],
    }
    assert matches, "Evidence comparison failed"
    matches = not any(e["event_key"] == f"allocation_check:{step}" for e in after["events"])
    assert matches, "Evidence comparison failed"
    matches = len(await binding_writes(c, original.headers["Idempotency-Key"])) == 1
    assert matches, "Evidence comparison failed"


async def test_active_unproven_prior_seat_is_not_projected_as_free(procurement):
    c = procurement
    root, _, batch, step, original = await interrupted_batch(c, "after")
    [emp] = (await detail(c, root, "hr"))["procurement_result"]["deliveries"]
    assert emp["person_id"] == "emp"
    async with c["service"].connection() as conn:
        await conn.execute(
            "DELETE FROM mockcorp_receipts WHERE tenant=%s AND key=%s",
            (c["tenant"], emp["receipt_key"]),
        )
    before = {**await facts(c, batch), **await history(c, batch)}
    matches = before["supplier"]["seats"][emp["seat_id"]]["active"] is True
    assert matches, "Evidence comparison failed"
    assert_unproven_pending(await detail(c, root, "hr"), batch, delivered=0)
    response = await allocation_check(c, root)
    assert response.is_success
    view = response.json()
    assert view["verification"] == {
        "outcome": "verified_delivered",
        "batch_request_id": batch,
        "checked_steps": [step],
    }
    result = view["procurement_result"]
    assert not result.get("pending_verification") and "pending_seats" not in result
    [peer] = result["deliveries"]
    matches = (peer["person_id"], peer["receipt_key"]) == (
        "peer",
        original.headers["Idempotency-Key"],
    )
    assert matches, "Evidence comparison failed"
    after = {**await facts(c, batch), **await history(c, batch)}
    matches = after["supplier"] == before["supplier"] and after["receipts"] == before["receipts"]
    assert matches, "Evidence comparison failed"
    matches = after["journal"] == before["journal"] and after["ledger"] == before["ledger"]
    assert matches, "Evidence comparison failed"


@pytest.mark.parametrize("bound", [False, True], ids=["standalone", "caller-transaction"])
async def test_available_licenses_keeps_one_snapshot_while_peer_settles(procurement, bound):
    from apps.api.procurement import read_available_licenses

    c = procurement
    root, order, batch, step, original = await interrupted_batch(c, "crash")
    service = c["service"]
    # Establish a real caller-owned snapshot. The API must not try to reset its isolation.
    async with service.connection() as conn, conn.transaction():
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        await conn.execute("SELECT 1 FROM mockcorp_state WHERE tenant=%s", (c["tenant"],))
        if bound:
            reader = service.on_connection(conn)
            verify_checked(
                await allocation_check(c, root), batch, step, "verified_not_committed", 1, 2
            )
            items, complete = await read_available_licenses(
                reader.current_subject("hr", c["tenant"]), reader
            )
            assert complete
            assert next(i["available"] for i in items if i["order_id"] == order) == 1
        else:
            assert await available(c, order) == 1
            verify_checked(
                await allocation_check(c, root), batch, step, "verified_not_committed", 1, 2
            )
    assert await available(c, order) == 2
    matches = await binding_writes(c, original.headers["Idempotency-Key"]) == []
    assert matches, "Evidence comparison failed"


async def test_inactive_unknown_seat_remains_visible_for_reconciliation(procurement):
    from psycopg.types.json import Jsonb

    c = procurement
    root, _, batch, _, original = await interrupted_batch(c, "after")
    key = original.headers["Idempotency-Key"]
    before = await facts(c, batch)
    [receipt] = [r for r in before["receipts"] if r["key"] == key]
    seat_id = receipt["response"]["result"]["id"]
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE mockcorp_state SET state=jsonb_set(state,ARRAY['seats',%s,'active'],%s) "
            "WHERE tenant=%s",
            (seat_id, Jsonb(False), c["tenant"]),
        )
    before = {**await facts(c, batch), **await history(c, batch)}
    view = await detail(c, root, "hr")
    result = view["procurement_result"]
    assert (
        result["delivered_seats"],
        result["pending_verification_seats"],
        result["pending_seats"],
    ) == (1, 1, 1)
    assert result["pending_verification"][0]["display_name"] == "小陈"
    assert view["allocation_scope"]["available"] is False
    response = await allocation_check(c, root)
    matches = (response.status_code, response.json().get("detail")) == (503, UNAVAILABLE)
    assert matches, "Evidence comparison failed"
    matches = {**await facts(c, batch), **await history(c, batch)} == before
    assert matches, "Evidence comparison failed"


async def test_allocation_check_post_fence_timeout_keeps_reservation_until_retry(procurement):
    c = procurement
    root, _, batch, step, original = await interrupted_batch(c, "before", high=True)
    key = original.headers["Idempotency-Key"]
    before = {**await facts(c, batch), **await history(c, batch)}
    calls = []

    async def lose_recheck(request):
        if request.url.path in (RECEIPTS_PATH, "/v1/money/seats"):
            calls.append(request.url.path)
        if len(calls) % 2 == 0 and request.url.path == RECEIPTS_PATH:
            raise httpx.ReadTimeout("second receipt read timed out", request=request)

    hooks = c["provider"].event_hooks["request"]
    hooks.append(lose_recheck)
    try:
        for _ in range(2):
            response = await allocation_check(c, root)
            assert response.status_code == 503
            matches = response.json()["detail"] == UNAVAILABLE
            assert matches, "Evidence comparison failed"
    finally:
        hooks.remove(lose_recheck)
    assert calls == [RECEIPTS_PATH] * 4
    fenced = {**await facts(c, batch), **await history(c, batch)}
    procurement_gate, finance_gate = fenced["gates"]
    matches = (
        procurement_gate["gate_id"],
        procurement_gate["status"],
        procurement_gate["revoked_at"],
    ) == ("procurement", "completed", None)
    assert matches, "Evidence comparison failed"
    matches = finance_gate["gate_id"] == "finance" and finance_gate["revoked_at"]
    assert matches, "Evidence comparison failed"
    matches = finance_gate["status"] == "blocked"
    assert matches, "Evidence comparison failed"
    matches = (fenced["job_status"], fenced["last_error"]) == ("blocked", STOPPED)
    assert matches, "Evidence comparison failed"
    matches = fenced["journal"] == before["journal"]
    assert matches, "Evidence comparison failed"
    [fence_event] = [event for event in fenced["events"] if event not in before["events"]]
    matches = (
        fence_event["request_id"],
        fence_event["event_key"],
        fence_event["status"],
        fence_event["actor"],
        fence_event["summary"],
    ) == (batch, "allocation_fence", "blocked", "user:hr", {"reason": STOPPED})
    assert matches, "Evidence comparison failed"
    matches = not any(e["event_key"].startswith("allocation_check:") for e in fenced["events"])
    assert matches, "Evidence comparison failed"
    async with c["service"].connection() as conn:
        audit = await (
            await conn.execute(
                "SELECT request_id,actor,payload FROM audit_events WHERE tenant=%s "
                "AND action='procurement.allocation_fence'",
                (c["tenant"],),
            )
        ).fetchall()
    matches = audit == [
        {
            "request_id": batch,
            "actor": "user:hr",
            "payload": {
                "request_id": batch,
                "parent_request_id": root,
            },
        }
    ]
    assert matches, "Evidence comparison failed"
    matches = len(fenced["audit"]) == len(before["audit"]) + 1
    assert matches, "Evidence comparison failed"
    [entry] = fenced["journal"]["steps"]
    matches = entry["outcome_unknown"] is True
    assert matches, "Evidence comparison failed"
    result = (await detail(c, root, "hr"))["procurement_result"]
    assert result["pending_verification"][0]["person_id"] == "peer"
    assert result["delivered_seats"] == result["pending_seats"] == 1
    verify_checked(await allocation_check(c, root), batch, step, "verified_not_committed", 1, 2)
    after = await facts(c, batch)
    matches = after["supplier"] == before["supplier"] and after["receipts"] == before["receipts"]
    assert matches, "Evidence comparison failed"
    matches = after["ledger"] == before["ledger"]
    assert matches, "Evidence comparison failed"
    matches = await binding_writes(c, key) == []
    assert matches, "Evidence comparison failed"


async def available(c, order):
    response = await c["client"].get("/v1/procurement/available-licenses", headers=auth("hr"))
    assert response.is_success
    return next((i["available"] for i in response.json()["items"] if i["order_id"] == order), 0)


async def interrupted_worker(c, request_id, *, committed=False, park=True):
    sent = []

    async def track(request):
        if request.method == "POST" and request.url.path == "/v1/money/seats":
            sent.append(request.headers["Idempotency-Key"])
            if len(sent) == 1 and not committed:
                raise CancelledError

    async def crash_after_commit(response):
        if committed and response.request.url.path == "/v1/money/seats" and len(sent) == 1:
            assert response.status_code == 201
            raise CancelledError

    hooks = c["provider"].event_hooks
    hooks["request"].append(track)
    hooks["response"].append(crash_after_commit)
    try:
        with pytest.raises(CancelledError):
            await c["jobs"].run(request_id)
        crashed = await history(c, request_id)
        if park:
            await c["jobs"].run(request_id)
            parked = await history(c, request_id)
            await c["jobs"].run(request_id)
        else:
            parked = crashed
    finally:
        hooks["request"].remove(track)
        hooks["response"].remove(crash_after_commit)
    matches = await history(c, request_id) == parked
    assert matches, "Evidence comparison failed"
    if park:
        matches = (parked["job_status"], parked["last_error"]) == ("blocked", STOPPED)
        assert matches, "Evidence comparison failed"
    [entry] = [e for e in parked["journal"]["steps"] if e["operation"] == "money.bind_seat"]
    matches = (entry["outcome_unknown"], entry["attempts"], sent) == (True, 1, [entry["key"]])
    assert matches, "Evidence comparison failed"
    matches = crashed["journal"]["status"] == "running"
    assert matches, "Evidence comparison failed"
    if park:
        matches = parked["journal"] == {**crashed["journal"], "status": "blocked"}
        assert matches, "Evidence comparison failed"
    matches = len(await binding_writes(c, entry["key"])) == int(committed)
    assert matches, "Evidence comparison failed"
    return entry


async def allocation_audit(c):
    async with c["service"].connection() as conn:
        return await (
            await conn.execute(
                "SELECT request_id,action,payload FROM audit_events WHERE tenant=%s "
                "AND action IN ('procurement.allocation_parked','procurement.allocation_check') "
                "ORDER BY id",
                (c["tenant"],),
            )
        ).fetchall()


@pytest.mark.parametrize("interruption", ["crash", "before", "after"])
async def test_crash_park_and_settlement_audit_reference_the_batch(procurement, interruption):
    c = procurement
    root, _, batch, step, original = await interrupted_batch(c, interruption)
    await c["jobs"].run(batch)
    matches = (await history(c, batch))["last_error"] == STOPPED
    assert matches, "Evidence comparison failed"
    committed = interruption == "after"
    outcome = "verified_delivered" if committed else "verified_not_committed"
    verify_checked(
        await allocation_check(c, root),
        batch,
        step,
        outcome,
        2 if committed else 1,
        1 if committed else 2,
    )
    matches = await allocation_audit(c) == [
        {
            "request_id": batch,
            "action": "procurement.allocation_parked",
            "payload": {"request_id": batch, "reason": STOPPED},
        },
        {
            "request_id": batch,
            "action": "procurement.allocation_check",
            "payload": {
                "request_id": batch,
                "outcome": outcome,
                "checked_steps": [step],
            },
        },
    ]
    assert matches, "Evidence comparison failed"
    matches = len(await binding_writes(c, original.headers["Idempotency-Key"])) == int(committed)
    assert matches, "Evidence comparison failed"


@pytest.mark.parametrize("park", [True, False], ids=["parked", "before-restart"])
@pytest.mark.parametrize("committed", [False, True], ids=["missing", "committed"])
async def test_direct_original_binding_crash_parks_and_settles(procurement, committed, park):
    c = procurement
    await confirm_peer(c)
    created = await submit(c, [("ci-seat", 2)], who="hr", expected=11000, assignee_ids=["peer"])
    assert created.is_success
    row = created.json()
    root = row["id"]
    assert (await decide(c, root, row["plan_hash"], "procurement", "lead")).is_success
    entry = await interrupted_worker(c, root, committed=committed, park=park)
    view = await detail(c, root, "hr")
    if park:
        assert (view["status"], view["waiting_reason"]) == ("blocked", STOPPED)
    else:
        assert root in await c["jobs"].due()
    result = view["procurement_result"]
    [order] = result["orders"]
    matches = result["pending_verification"] == [
        dict(
            person_id="peer",
            display_name="小陈",
            batch_request_id=root,
            step_id=entry["step_id"],
            item_id="ci-seat",
            order_id=order,
        ),
    ]
    assert matches, "Evidence comparison failed"
    if park:
        assert (
            result["delivered_seats"],
            result["pending_verification_seats"],
            result["pending_seats"],
        ) == (0, 1, 1)
    before = {**await facts(c, root), **await history(c, root)}
    outcome = "verified_delivered" if committed else "verified_not_committed"
    checked = verify_checked(
        await allocation_check(c, root),
        root,
        entry["step_id"],
        outcome,
        int(committed),
        2 - int(committed),
    )
    assert checked["status"] == "blocked"
    if committed:
        assert checked["procurement_result"]["status"] == "partially_delivered"
    matches = {d["person_id"] for d in checked["procurement_result"]["deliveries"]} == (
        {"peer"} if committed else set()
    )
    assert matches, "Evidence comparison failed"
    after = {**await facts(c, root), **await history(c, root)}
    assert_finances_unchanged(before, after)
    matches = all(after[k] == before[k] for k in ("supplier", "receipts", "journal"))
    assert matches, "Evidence comparison failed"
    matches = after["job_status"] == "completed"
    assert matches, "Evidence comparison failed"
    matches = len(await binding_writes(c, entry["key"])) == int(committed)
    assert matches, "Evidence comparison failed"
    async with c["service"].connection() as conn:
        metadata = await (
            await conn.execute(
                "SELECT department_id FROM mockcorp_asset_metadata WHERE tenant=%s "
                "AND system='money' AND resource_id=%s",
                (c["tenant"], order),
            )
        ).fetchone()
    matches = metadata == {"department_id": "front"}
    assert matches, "Evidence comparison failed"
    created = await post(
        c, f"/v1/procurement/requests/{root}/revise", batch_body(order, ["lead"]), who="hr"
    )
    assert created.is_success
    batch = created.json()
    assert (await decide(c, batch["id"], batch["plan_hash"], "procurement", "lead")).is_success
    await c["jobs"].run(batch["id"])
    assert (await detail(c, batch["id"], "hr"))["status"] == "succeeded"


async def approved_direct_purchase(c, quantity=2, *, assignee_ids=("peer",)):
    if "peer" in assignee_ids:
        await confirm_peer(c)
    created = await submit(
        c,
        [("ci-seat", quantity)],
        who="hr",
        expected=5500 * quantity,
        assignee_ids=list(assignee_ids),
    )
    assert created.is_success
    row = created.json()
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).is_success
    return row["id"]


async def test_single_seat_check_completes_original(procurement):
    c = procurement
    root = await approved_direct_purchase(c, 1)
    entry = await interrupted_worker(c, root, committed=True, park=False)
    response = await allocation_check(c, root)
    assert response.is_success
    view = response.json()
    assert view["verification"]["checked_steps"] == [entry["step_id"]]
    assert view["status"] == "succeeded" and view["current_gate"] is None
    assert view["procurement_result"]["status"] == "delivered"
    assert view["procurement_result"]["delivered_seats"] == 1
    matches = (await history(c, root))["job_status"] == "completed"
    assert matches, "Evidence comparison failed"


async def test_corrupted_direct_payment_keeps_pending_recipient(procurement):
    c = procurement
    root = await approved_direct_purchase(c)
    entry = await interrupted_worker(c, root)
    journal = (await history(c, root))["journal"]
    [payment] = [e for e in journal["steps"] if e["operation"] == "money.create_order"]
    async with c["service"].connection() as conn:
        deleted = await conn.execute(
            "DELETE FROM mockcorp_receipts WHERE tenant=%s AND key=%s",
            (c["tenant"], payment["key"]),
        )
        assert deleted.rowcount == 1
    before = {**await facts(c, root), **await history(c, root)}
    view = await detail(c, root, "hr")
    [pending] = view["procurement_result"]["pending_verification"]
    assert (pending["person_id"], pending["display_name"], pending["step_id"]) == (
        "peer",
        "小陈",
        entry["step_id"],
    )
    assert "pending_seats" not in view["procurement_result"]
    assert view["allocation_scope"]["available"] is False
    response = await allocation_check(c, root)
    matches = (response.status_code, response.json()) == (503, {"detail": UNAVAILABLE})
    assert matches, "Evidence comparison failed"
    matches = {**await facts(c, root), **await history(c, root)} == before
    assert matches, "Evidence comparison failed"


async def test_due_prioritizes_new_work_over_parked_and_checked_batches(procurement):
    c = procurement
    # Reuse the last paid seat for a distinct recipient, then queue a new SKU.
    root, order, settled, step, _ = await interrupted_batch(c, "after")
    verify_checked(await allocation_check(c, root), settled, step, "verified_delivered", 2, 1)
    response = await post(
        c, f"/v1/procurement/requests/{root}/revise", batch_body(order, ["lead"]), who="hr"
    )
    assert response.is_success
    batch = response.json()
    parked = batch["id"]
    assert (await decide(c, parked, batch["plan_hash"], "procurement", "lead")).is_success
    await interrupted_worker(c, parked)
    created = await submit(
        c, [("observability-seat", 1)], who="hr", expected=75000, assignee_ids=["hr"]
    )
    assert created.is_success
    row = created.json()
    fresh = row["id"]
    assert (await decide(c, fresh, row["plan_hash"], "procurement", "lead")).is_success
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE background_jobs SET due_at=now()-interval '2 days' WHERE request_id IN (%s,%s)",
            (settled, parked),
        )
        # Keep this test's fresh job ahead of jobs left by other tenants.
        await conn.execute(
            "UPDATE background_jobs SET due_at=now()-interval '1 day' WHERE request_id=%s",
            (fresh,),
        )
    matches = await c["jobs"].due(limit=1) == [fresh]
    assert matches, "Evidence comparison failed"
    due = await c["jobs"].due(limit=100)
    matches = settled not in due and parked not in due
    assert matches, "Evidence comparison failed"
    await interrupted_worker(c, fresh, park=False)
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE background_jobs SET due_at=now()-interval '1 day' WHERE request_id=%s",
            (fresh,),
        )
    matches = await c["jobs"].due(limit=1) == [fresh]
    assert matches, "Evidence comparison failed"
    due = await c["jobs"].due(limit=100)
    matches = settled not in due and parked not in due
    assert matches, "Evidence comparison failed"


async def test_owner_without_create_capability_cannot_check(procurement):
    c = procurement
    root, _, batch, _, _ = await interrupted_batch(c, "before")
    settings = c["holder"][0]
    demoted = settings.model_copy(
        update={
            "auth_credentials": [
                credential.model_copy(update={"role": "intern", "roles": [], "capabilities": []})
                if credential.user_id == "hr"
                else credential
                for credential in settings.auth_credentials
            ]
        }
    )
    before = {**await facts(c, batch), **await history(c, batch)}
    calls = []

    async def track(request):
        calls.append(request.url.path)

    c["provider"].event_hooks["request"].append(track)
    c["holder"][0] = demoted
    c["api"].state.settings = demoted
    try:
        response = await allocation_check(c, root)
        assert response.status_code == 403
        # The live intern still owns the request, but OPA rejects approval.create.
        matches = response.json()["detail"] != "subject_inactive"
        assert matches, "Evidence comparison failed"
    finally:
        c["holder"][0] = settings
        c["api"].state.settings = settings
        c["provider"].event_hooks["request"].remove(track)
    assert calls == []
    matches = {**await facts(c, batch), **await history(c, batch)} == before
    assert matches, "Evidence comparison failed"


async def submit_reuse(c, order, person):
    body = batch_body(order, [person])
    del body["allocation_order_id"]
    response = await post(c, "/v1/procurement/requests", body, who="hr")
    assert response.is_success
    return response.json()


async def test_regular_reuse_crash_keeps_last_seat_reserved(procurement):
    c = procurement
    root, order = await paid_stock(c, quantity=2, assigned=["emp"])
    assert await available(c, order) == 1
    interrupted = await submit_reuse(c, order, "peer")
    competing = await submit_reuse(c, order, "lead")
    for row in (interrupted, competing):
        assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).is_success
    entry = await interrupted_worker(c, interrupted["id"])
    assert await available(c, order) == 0
    before = await facts(c, root)
    await c["jobs"].run(competing["id"])
    view = await detail(c, competing["id"], "hr")
    assert (view["status"], view["waiting_reason"]) == (
        "blocked",
        "procurement_reuse_license_capacity_changed",
    )
    after = await facts(c, root)
    assert_finances_unchanged(before, after)
    matches = all(after[k] == before[k] for k in ("supplier", "receipts"))
    assert matches, "Evidence comparison failed"
    matches = await binding_writes(c, entry["key"]) == []
    assert matches, "Evidence comparison failed"


async def test_allocation_check_no_pending_is_read_only_for_employee_owner(procurement):
    c = procurement
    submitted = await submit(c, [("ci-seat", 1)], who="emp", expected=5500)
    assert submitted.is_success
    request_id = submitted.json()["id"]
    before = await facts(c, request_id)
    latest = await detail(c, request_id, "emp")
    calls = []

    async def track(request):
        calls.append(request.url.path)

    hooks = c["provider"].event_hooks["request"]
    hooks.append(track)
    try:
        response = await allocation_check(c, request_id, who="emp")
        assert response.status_code == 200
    finally:
        hooks.remove(track)
    matches = response.json() == {
        **latest,
        "verification": {"outcome": "no_pending_verification", "checked_steps": []},
    }
    assert matches, "Evidence comparison failed"
    assert calls == []
    matches = await facts(c, request_id) == before
    assert matches, "Evidence comparison failed"


async def test_last_seat_check_does_not_complete_with_inactive_prior_seat(procurement):
    c = procurement
    root = await approved_direct_purchase(c, 2, assignee_ids=("emp", "peer"))
    count = 0

    async def interrupt(response):
        nonlocal count
        if response.request.url.path == "/v1/money/seats":
            assert response.status_code == 201
            count += 1
            if count == 2:
                raise CancelledError

    hooks = c["provider"].event_hooks["response"]
    hooks.append(interrupt)
    try:
        with pytest.raises(CancelledError):
            await c["jobs"].run(root)
    finally:
        hooks.remove(interrupt)
    assert count == 2
    journal = (await history(c, root))["journal"]
    first, last = [e for e in journal["steps"] if e["operation"] == "money.bind_seat"]
    matches = first["status"] == "succeeded" and last["outcome_unknown"]
    assert matches, "Evidence comparison failed"
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE mockcorp_state SET state=jsonb_set(state,ARRAY['seats',%s,'active'],'false') "
            "WHERE tenant=%s",
            (first["result"]["id"], c["tenant"]),
        )
    before = await facts(c, root)
    checked = await allocation_check(c, root)
    assert checked.is_success
    view = checked.json()
    assert view["verification"]["outcome"] == "verified_delivered"
    assert view["verification"]["checked_steps"] == [last["step_id"]]
    assert view["status"] == "blocked"
    matches = (
        next(g for g in view["gates"] if g["gate_id"] == view["current_gate"])["status"]
        == "blocked"
    )
    assert matches, "Evidence comparison failed"
    matches = all(g["status"] != "completed" for g in view["gates"])
    assert matches, "Evidence comparison failed"
    matches = (await history(c, root))["job_status"] == "completed"
    assert matches, "Evidence comparison failed"
    after = await facts(c, root)
    matches = after["supplier"] == before["supplier"] and after["receipts"] == before["receipts"]
    assert matches, "Evidence comparison failed"
    matches = any(e["event_key"] == "allocation_check:" + last["step_id"] for e in after["events"])
    assert matches, "Evidence comparison failed"


async def test_ordinary_revision_pending_projects_and_checks_from_root(procurement):
    c = procurement
    root, order = await paid_stock(c, quantity=3, assigned=["emp"])
    await confirm_peer(c)
    body = batch_body(order, ["peer"])
    del body["allocation_order_id"]
    created = await post(c, f"/v1/procurement/requests/{root}/revise", body, who="hr")
    assert created.is_success
    row = created.json()
    batch = row["id"]
    matches = not row["snapshot"]["procurement"].get("allocation_order_id")
    assert matches, "Evidence comparison failed"
    assert (await decide(c, batch, row["plan_hash"], "procurement", "lead")).is_success
    entry = await interrupted_worker(c, batch, committed=True)
    for rid in (root, batch):
        view = await detail(c, rid, "hr")
        result = view["procurement_result"]
        assert result["delivered_seats"] == 1
        if rid == root:
            assert result["pending_seats"] == 1
        [pending] = result["pending_verification"]
        assert (pending["person_id"], pending["order_id"], pending["batch_request_id"]) == (
            "peer",
            order,
            batch,
        )
    view = await detail(c, root, "hr")
    assert view["allocation_scope"] == {
        "available": False,
        "reason": "procurement_revision_already_replaced",
    }
    assert view["can_check_allocation"] is True
    before = await facts(c, batch)
    response = await allocation_check(c, root)
    assert response.is_success
    matches = response.json()["verification"] == {
        "outcome": "verified_delivered",
        "batch_request_id": batch,
        "checked_steps": [entry["step_id"]],
    }
    assert matches, "Evidence comparison failed"
    for rid in (root, batch):
        result = (await detail(c, rid, "hr"))["procurement_result"]
        assert result["delivered_seats"] == 2
        assert not result.get("pending_verification")
    after = await facts(c, batch)
    matches = all(after[k] == before[k] for k in ("supplier", "receipts", "ledger"))
    assert matches, "Evidence comparison failed"


async def test_multisku_corrupted_payment_keeps_pending_recipient(procurement):
    c = procurement
    await confirm_peer(c)
    created = await submit(
        c,
        [("ci-seat", 1), ("observability-seat", 1)],
        who="hr",
        expected=80500,
        assignee_ids=["peer"],
    )
    assert created.is_success
    row = created.json()
    root = row["id"]
    assert (await decide(c, root, row["plan_hash"], "procurement", "lead")).is_success

    async def interrupt(request):
        if request.url.path == "/v1/money/seats":
            raise CancelledError

    hooks = c["provider"].event_hooks["request"]
    hooks.append(interrupt)
    try:
        with pytest.raises(CancelledError):
            await c["jobs"].run(root)
    finally:
        hooks.remove(interrupt)
    await c["jobs"].run(root)
    journal = (await history(c, root))["journal"]
    entry = next(e for e in journal["steps"] if e.get("outcome_unknown"))
    async with c["service"].connection() as conn:
        row = await c["service"].row(conn, root, c["subjects"]["hr"])
        plan = c["service"].cipher.open(row["execution_payload"], c["tenant"], root)
        bind = next(s for s in plan.steps if s.id == entry["step_id"])
        payment = next(
            e for e in journal["steps"] if e["step_id"] == bind.arguments["order_id"].step
        )
        deleted = await conn.execute(
            "DELETE FROM mockcorp_receipts WHERE tenant=%s AND key=%s",
            (c["tenant"], payment["key"]),
        )
        assert deleted.rowcount == 1
    before = await facts(c, root)
    view = await detail(c, root, "hr")
    [pending] = view["procurement_result"]["pending_verification"]
    assert (pending["person_id"], pending["step_id"]) == ("peer", entry["step_id"])
    assert view["allocation_scope"]["available"] is False
    response = await allocation_check(c, root)
    matches = (response.status_code, response.json()) == (503, {"detail": UNAVAILABLE})
    assert matches, "Evidence comparison failed"
    matches = await facts(c, root) == before
    assert matches, "Evidence comparison failed"


@pytest.mark.parametrize("committed", [True, False])
async def test_mcp_receipt_verifies_without_http_receipt_path(procurement, committed):
    c = procurement
    root, _, batch, step, _ = await interrupted_batch(c, "after" if committed else "crash")
    before = await facts(c, batch)
    settings = c["holder"][0].model_copy(update={"mockcorp_transport": "mcp_stdio"})
    c["holder"][0] = c["api"].state.settings = settings
    calls = []

    async def deny_http(request):
        if request.url.path == RECEIPTS_PATH:
            calls.append(request.url.path)
            raise httpx.ConnectError("HTTP receipt unavailable", request=request)

    hooks = c["provider"].event_hooks["request"]
    hooks.append(deny_http)
    try:
        response = await allocation_check(c, root)
    finally:
        hooks.remove(deny_http)
    verify_checked(
        response,
        batch,
        step,
        "verified_delivered" if committed else "verified_not_committed",
        2 if committed else 1,
        1 if committed else 2,
    )
    assert calls == []
    after = await facts(c, batch)
    matches = all(after[k] == before[k] for k in ("supplier", "receipts", "ledger"))
    assert matches, "Evidence comparison failed"


async def test_reusable_license_department_and_capacity_share_snapshot(procurement):
    from core.procurement.intake import reusable_license

    c = procurement
    _, order = await paid_stock(c, quantity=2, assigned=["emp"])
    service = c["service"]

    async def read():
        async with service.connection() as reader:
            try:
                value = await reusable_license(reader, c["tenant"], "front", order, "ci-seat", 1)
                return value["available"]
            except ApprovalError as exc:
                return exc.detail

    async with service.connection() as writer, writer.transaction():
        # Pause the capacity scan; ownership and occupied capacity change in one commit.
        await writer.execute("LOCK TABLE execution_runs IN ACCESS EXCLUSIVE MODE")
        task = create_task(read())
        await wait_for_blocked(writer, relation="execution_runs")
        await writer.execute(
            "UPDATE mockcorp_asset_metadata SET department_id='back',"
            "data=jsonb_set(data,'{cost_department_id}', '\"back\"') "
            "WHERE tenant=%s AND resource_id=%s",
            (c["tenant"], order),
        )
        await writer.execute(
            "UPDATE mockcorp_state SET state=jsonb_set(state,ARRAY['orders',%s,'quantity'],'3') "
            "WHERE tenant=%s",
            (order, c["tenant"]),
        )
    assert await task in (1, "procurement_reuse_license_unqualified")
    assert await read() == "procurement_reuse_license_unqualified"


async def test_real_onboarding_unknown_is_not_t15_reservation(procurement):
    from core.procurement.intake import license_usage
    from core.tools.execution import UNRESOLVED_OUTCOME, is_allocation_bind

    from tests.test_p5_onboarding_integration import prepare_person, prepare_template
    from tests.test_p7_procurement_integration import quote

    c = procurement
    await prepare_template(c)
    await prepare_person(c, "emp", username="t15_p5_onboarding")
    priced = (await quote(c, "ci-seat", 1)).json()
    body = {
        "text": "入职并采购开发工具",
        "today": business_today().isoformat(),
        "target_person_ids": ["emp"],
        "procurement": {
            "purpose": "入职",
            "expected_total_cents": 5500,
            "lines": [{"item_id": "ci-seat", "quantity": 1, "quote": priced["quote"]}],
        },
    }
    preview = await post(c, "/v1/plans/preview", body)
    assert preview.is_success
    result = preview.json()
    created = await post(
        c,
        "/v1/approval-requests",
        {
            **body,
            "auto_execute": True,
            "confirmed_plan_digest": result["confirmation_digest"],
            "auto_confirmation": result["auto_confirmation"],
        },
    )
    assert created.is_success
    row = created.json()
    rid = row["id"]
    assert (await decide(c, rid, row["plan_hash"], "foundation", "lead")).is_success
    await c["jobs"].run(rid)
    assert (await decide(c, rid, row["plan_hash"], "procurement", "lead")).is_success

    authorized, release = Event(), Event()

    async def pause_bind(response):
        if json.loads(response.request.content)["input"].get("action") == "money.bind_seat":
            authorized.set()
            await release.wait()

    hooks = c["policy"]._client.event_hooks["response"]
    hooks.append(pause_bind)
    try:
        async with timeout(30):
            task = create_task(c["jobs"].run(rid))
            await authorized.wait()
            async with c["service"].connection() as conn, conn.transaction():
                await conn.execute(
                    "SELECT tenant FROM mockcorp_state WHERE tenant=%s FOR UPDATE", (c["tenant"],)
                )
                release.set()
                await wait_for_blocked(conn, "mockcorp_state")
                journal = (await history(c, rid))["journal"]
                matches = any(
                    e.get("outcome_unknown") and e["operation"] == "money.bind_seat"
                    for e in journal["steps"]
                )
                assert matches, "Evidence comparison failed"
                task.cancel()
                with pytest.raises(CancelledError):
                    await task
    finally:
        release.set()
        hooks.remove(pause_bind)
    journal = (await history(c, rid))["journal"]
    [bind] = [e for e in journal["steps"] if e["operation"] == "money.bind_seat"]
    matches = bind["outcome_unknown"]
    assert matches, "Evidence comparison failed"
    [order] = [
        e["result"]["id"] for e in journal["steps"] if e["operation"] == "money.create_order"
    ]
    async with c["service"].connection() as conn:
        row = await c["service"].row(conn, rid, c["subjects"]["emp"])
        matches = row["snapshot"]["onboarding_p5"]
        assert matches, "Evidence comparison failed"
        matches = not is_allocation_bind(row, bind["operation"])
        assert matches, "Evidence comparison failed"
        matches = (await license_usage(conn, c["tenant"], [order]))[order] == {
            "occupied": 0,
            "reserved": 0,
            "reserved_people": set(),
            "reserved_sources": {},
        }
        assert matches, "Evidence comparison failed"
        unresolved = await (
            await conn.execute(
                f"SELECT ({UNRESOLVED_OUTCOME}) AS unresolved FROM approval_requests a "
                "JOIN background_jobs j ON j.request_id=a.id "
                "JOIN execution_runs r ON r.request_id=a.id "
                "WHERE a.id=%s",
                (rid,),
            )
        ).fetchone()
        matches = unresolved["unresolved"]
        assert matches, "Evidence comparison failed"
    response = await allocation_check(c, rid, "emp")
    matches = (response.status_code, response.json()) == (404, {"detail": "approval_not_found"})
    assert matches, "Evidence comparison failed"


async def test_r7_multisku_missing_receipt_rejects_revision_and_refund(procurement):
    c = procurement
    await confirm_peer(c)
    created = await submit(
        c,
        [("ci-seat", 1), ("observability-seat", 1)],
        who="hr",
        expected=80500,
        assignee_ids=["peer"],
    )
    assert created.is_success
    row = created.json()
    root = row["id"]
    assert (await decide(c, root, row["plan_hash"], "procurement", "lead")).is_success
    sent = []

    async def interrupt(request):
        if request.url.path == "/v1/money/seats":
            sent.append(request.headers["Idempotency-Key"])
            if len(sent) == 2:
                raise httpx.ReadTimeout("second binding interrupted", request=request)

    hooks = c["provider"].event_hooks["request"]
    hooks.append(interrupt)
    try:
        await c["jobs"].run(root)
    finally:
        hooks.remove(interrupt)
    assert len(sent) == 2
    checked = await allocation_check(c, root)
    assert checked.is_success
    matches = checked.json()["verification"]["outcome"] == "verified_not_committed"
    assert matches, "Evidence comparison failed"
    before = await facts(c, root)
    journal = (await history(c, root))["journal"]
    orders = checked.json()["procurement_result"]["orders"]
    assert len(orders) == 2
    body = batch_body(orders[0], ["peer"])
    del body["allocation_order_id"]
    body["lines"] = [
        {"item_id": value["item"], "quantity": 1, "reuse_order_id": oid, "assignee_ids": ["peer"]}
        for oid, value in before["supplier"]["orders"].items()
    ]
    revised = await post(c, f"/v1/procurement/requests/{root}/revise", body, who="hr")
    assert revised.status_code == 409
    matches = (
        revised.json()["detail"] == "procurement_existing_effects_require_original_reconciliation"
    )
    assert matches, "Evidence comparison failed"
    refunded = await post(
        c,
        f"/v1/procurement/requests/{root}/refunds",
        {"order_id": orders[0], "amount_cents": 1, "reason": "refund original payment"},
        who="hr",
    )
    assert refunded.status_code == 409
    matches = (
        refunded.json()["detail"] == "procurement_existing_effects_require_original_reconciliation"
    )
    assert matches, "Evidence comparison failed"
    matches = await facts(c, root) == before
    assert matches, "Evidence comparison failed"
    matches = (await history(c, root))["journal"] == journal
    assert matches, "Evidence comparison failed"
    matches = await binding_writes(c, sent[1]) == []
    assert matches, "Evidence comparison failed"


async def test_r7_ordinary_missing_receipt_restores_allocation(procurement):
    c = procurement
    root, order = await paid_stock(c, quantity=2, assigned=["emp"])
    await confirm_peer(c)
    body = batch_body(order, ["peer"])
    del body["allocation_order_id"]
    created = await post(c, f"/v1/procurement/requests/{root}/revise", body, who="hr")
    assert created.is_success
    row = created.json()
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).is_success
    entry = await interrupted_worker(c, row["id"])
    checked = await allocation_check(c, root)
    assert checked.is_success
    matches = checked.json()["verification"]["outcome"] == "verified_not_committed"
    assert matches, "Evidence comparison failed"
    matches = checked.json()["allocation_scope"]["available"] is True
    assert matches, "Evidence comparison failed"
    before = await facts(c, root)
    journal = (await history(c, row["id"]))["journal"]
    revised = await post(
        c, f"/v1/procurement/requests/{root}/revise", batch_body(order, ["peer"]), who="hr"
    )
    assert revised.is_success
    child = revised.json()
    assert (await decide(c, child["id"], child["plan_hash"], "procurement", "lead")).is_success
    await c["jobs"].run(child["id"])
    assert (await detail(c, child["id"], "hr"))["status"] == "succeeded"
    assert (await detail(c, root, "hr"))["procurement_result"]["delivered_seats"] == 2
    after = await facts(c, root)
    assert_finances_unchanged(before, after)
    matches = (await history(c, row["id"]))["journal"] == journal
    assert matches, "Evidence comparison failed"
    matches = await binding_writes(c, entry["key"]) == []
    assert matches, "Evidence comparison failed"


async def manually_close_allocation(c, batch):
    from core.tools.reconciliation import (
        HttpEvidenceGateway,
        ReconciliationService,
        ResolutionDecision,
    )

    service = ReconciliationService(
        c["service"],
        HttpEvidenceGateway("http://supplier", auth("admin")["Authorization"], c["provider"]),
    )
    inspected = await service.inspect(batch, c["subjects"]["admin"])
    evidence = inspected["latest_evidence"]
    closed = await service.resolve(
        batch,
        ResolutionDecision(
            evidence_id=evidence["id"],
            journal_hash=evidence["journal_hash"],
            decision="accept_observed_state",
            reason="确认实际交付",
        ),
        c["subjects"]["admin"],
    )
    assert closed["status"] == "closed"


async def test_r7_manual_closure_preserved_by_check(procurement):
    c = procurement
    root, _, batch, _, _ = await interrupted_batch(c, "after")
    await manually_close_allocation(c, batch)

    async def closure_records():
        async with c["service"].connection() as conn:
            return [
                await (await conn.execute(sql, (batch,))).fetchall()
                for sql in (
                    "SELECT * FROM reconciliation_resolutions WHERE request_id=%s",
                    "SELECT * FROM background_jobs WHERE request_id=%s",
                )
            ]

    records = await closure_records()
    matches = len(records[0]) == 1 and records[1][0]["last_error"] == "manual_case_closed"
    assert matches, "Evidence comparison failed"
    before = await facts(c, batch)
    original = await facts(c, root)
    saved = await history(c, batch)
    calls = []

    async def capture(request):
        calls.append(request.url.path)

    hooks = c["provider"].event_hooks["request"]
    hooks.append(capture)
    try:
        response = await allocation_check(c, root)
    finally:
        hooks.remove(capture)
    matches = (response.status_code, response.json()) == (
        409,
        {"detail": "reconciliation_already_closed"},
    )
    assert matches, "Evidence comparison failed"
    assert calls == []
    matches = await facts(c, batch) == before
    assert matches, "Evidence comparison failed"
    matches = await facts(c, root) == original
    assert matches, "Evidence comparison failed"
    matches = await history(c, batch) == saved
    assert matches, "Evidence comparison failed"
    matches = await closure_records() == records
    assert matches, "Evidence comparison failed"


@pytest.mark.parametrize("phase", ["fence", "settlement"])
async def test_r7_opa_revocation_rolls_back_check(procurement, phase):
    c = procurement
    root, _, batch, _, _ = await interrupted_batch(c, "before" if phase == "fence" else "after")
    before = {**await facts(c, batch), **await history(c, batch)}
    received = False
    revoked = False

    async def receipt_read(response):
        nonlocal received
        if response.request.url.path == RECEIPTS_PATH:
            received = True

    async def revoke(response):
        nonlocal revoked
        if (
            received
            and not revoked
            and json.loads(response.request.content)["input"].get("action") == "approval.create"
        ):
            settings = c["holder"][0]
            c["holder"][0] = settings.model_copy(
                update={
                    "auth_credentials": [i for i in settings.auth_credentials if i.user_id != "hr"]
                }
            )
            revoked = True

    provider_hooks = c["provider"].event_hooks["response"]
    policy_hooks = c["policy"]._client.event_hooks["response"]
    provider_hooks.append(receipt_read)
    policy_hooks.append(revoke)
    try:
        response = await allocation_check(c, root)
    finally:
        provider_hooks.remove(receipt_read)
        policy_hooks.remove(revoke)
    assert received and revoked
    matches = (response.status_code, response.json()) == (403, {"detail": "subject_inactive"})
    assert matches, "Evidence comparison failed"
    matches = {**await facts(c, batch), **await history(c, batch)} == before
    assert matches, "Evidence comparison failed"


async def test_r7_invisible_reservation_returns_capacity_only(procurement):
    c = procurement
    root, order = await paid_stock(c, quantity=3, assigned=["emp"])
    await confirm_peer(c)
    body = batch_body(order, ["peer"])
    del body["allocation_order_id"]
    created = await post(c, "/v1/procurement/requests", body, who="peer")
    assert created.is_success
    row = created.json()
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).is_success
    entry = await interrupted_worker(c, row["id"])
    hidden = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("hr"))
    assert hidden.status_code == 404
    assert await available(c, order) == 1
    result = (await detail(c, root, "hr"))["procurement_result"]
    assert result["delivered_seats"] == result["pending_seats"] == 1
    assert not result.get("pending_verification")
    assert "peer" not in json.dumps(result)
    before = await facts(c, root)
    rejected = await post(c, "/v1/procurement/requests", body, who="hr")
    matches = (rejected.status_code, rejected.json()) == (
        409,
        {"detail": "procurement_reuse_license_capacity_changed"},
    )
    assert matches, "Evidence comparison failed"
    matches = await facts(c, root) == before
    assert matches, "Evidence comparison failed"
    matches = await binding_writes(c, entry["key"]) == []
    assert matches, "Evidence comparison failed"


async def test_r8_invisible_reservation_after_approval(procurement):
    from core.procurement.intake import reusable_license

    c = procurement
    root, order = await paid_stock(c, quantity=3, assigned=["emp"])
    await confirm_peer(c)
    body = batch_body(order, ["peer"])
    del body["allocation_order_id"]

    async def approved(who):
        response = await post(c, "/v1/procurement/requests", body, who=who)
        assert response.is_success
        row = response.json()
        assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).is_success
        return row["id"]

    waiting = await approved("hr")
    hidden = await approved("peer")
    entry = await interrupted_worker(c, hidden)
    assert (
        await c["client"].get(f"/v1/approval-requests/{hidden}", headers=auth("hr"))
    ).status_code == 404
    assert await available(c, order) == 1
    before = await facts(c, root)
    async with c["service"].connection() as conn:
        for scope in ({}, {"service": c["service"], "subject": c["subjects"]["hr"]}):
            with pytest.raises(ApprovalError) as exc:
                await reusable_license(
                    conn, c["tenant"], "front", order, "ci-seat", 1, people=["peer"], **scope
                )
            assert (exc.value.status, exc.value.detail) == (
                409,
                "procurement_reuse_license_capacity_changed",
            )
        with pytest.raises(ApprovalError) as exc:
            await reusable_license(
                conn,
                c["tenant"],
                "front",
                order,
                "ci-seat",
                1,
                people=["peer"],
                service=c["service"],
                subject=c["subjects"]["peer"],
            )
        assert (exc.value.status, exc.value.detail) == (409, RECONCILIATION)
    matches = await facts(c, root) == before
    assert matches, "Evidence comparison failed"
    calls = []

    async def capture(request):
        calls.append((request.method, request.url.path))

    hooks = c["provider"].event_hooks["request"]
    hooks.append(capture)
    try:
        await c["jobs"].run(waiting)
    finally:
        hooks.remove(capture)
    view = await detail(c, waiting, "hr")
    assert view["status"] == "blocked"
    assert view["waiting_reason"] == "procurement_reuse_license_capacity_changed"
    assert all(method == "GET" and path == "/v1/money/ledger" for method, path in calls)
    after = await facts(c, root)
    assert_finances_unchanged(before, after)
    matches = after["supplier"] == before["supplier"] and after["receipts"] == before["receipts"]
    assert matches, "Evidence comparison failed"
    matches = await binding_writes(c, entry["key"]) == []
    assert matches, "Evidence comparison failed"


async def test_r8_corrupted_checked_batch_does_not_block_new_check(procurement):
    c = procurement
    root, order, old_batch, old_step, original = await interrupted_batch(c, "after")
    response = await allocation_check(c, root)
    assert response.is_success
    matches = response.json()["verification"]["outcome"] == "verified_delivered"
    assert matches, "Evidence comparison failed"
    old_key = original.headers["Idempotency-Key"]
    created = await post(
        c, f"/v1/procurement/requests/{root}/revise", batch_body(order, ["lead"]), who="hr"
    )
    assert created.is_success
    row = created.json()
    batch = row["id"]
    assert (await decide(c, batch, row["plan_hash"], "procurement", "lead")).is_success

    async def corrupt_prior_receipt(response):
        if response.request.url.path == "/v1/money/seats":
            assert response.status_code == 201
            async with c["service"].connection() as conn:
                await conn.execute(
                    "UPDATE mockcorp_receipts SET fingerprint='corrupt' WHERE tenant=%s AND key=%s",
                    (c["tenant"], old_key),
                )

    hooks = c["provider"].event_hooks["response"]
    hooks.append(corrupt_prior_receipt)
    try:
        entry = await interrupted_worker(c, batch, committed=True)
    finally:
        hooks.remove(corrupt_prior_receipt)
    result = (await detail(c, root, "hr"))["procurement_result"]
    assert [(p["batch_request_id"], p["person_id"]) for p in result["pending_verification"]] == [
        (old_batch, "peer"),
        (batch, "lead"),
    ]
    before = await facts(c, old_batch)
    saved = await history(c, old_batch)
    response = await allocation_check(c, root)
    assert response.is_success
    matches = response.json()["verification"] == {
        "outcome": "verified_delivered",
        "batch_request_id": batch,
        "checked_steps": [entry["step_id"]],
    }
    assert matches, "Evidence comparison failed"
    result = response.json()["procurement_result"]
    assert [(p["batch_request_id"], p["step_id"]) for p in result["pending_verification"]] == [
        (old_batch, old_step)
    ]
    matches = "lead" in {d["person_id"] for d in result["deliveries"]}
    assert matches, "Evidence comparison failed"
    matches = (
        len(await binding_writes(c, old_key)) == len(await binding_writes(c, entry["key"])) == 1
    )
    assert matches, "Evidence comparison failed"
    after = await facts(c, old_batch)
    assert_finances_unchanged(before, after)
    matches = after["supplier"] == before["supplier"] and after["receipts"] == before["receipts"]
    assert matches, "Evidence comparison failed"
    matches = await history(c, old_batch) == saved
    assert matches, "Evidence comparison failed"
    matches = after["parent"] == before["parent"] and after["gates"] == before["gates"]
    assert matches, "Evidence comparison failed"
    settled = await facts(c, old_batch)
    rejected = await allocation_check(c, root)
    matches = (rejected.status_code, rejected.json()) == (
        503,
        {"detail": "procurement_allocation_verification_unavailable"},
    )
    assert matches, "Evidence comparison failed"
    matches = await facts(c, old_batch) == settled
    assert matches, "Evidence comparison failed"


async def test_r9_last_authority_response_revocation(procurement):
    c = procurement
    submitted = await submit(c, [("ci-seat", 1)], who="emp", expected=5500)
    assert submitted.is_success
    root = submitted.json()["id"]
    before = await facts(c, root)
    checks = 0

    async def revoke(response):
        nonlocal checks
        query = json.loads(response.request.content)["input"]
        if query.get("action") == "approval.create" and query["user"]["id"] == "emp":
            checks += 1
            if checks == 2:
                settings = c["holder"][0]
                c["holder"][0] = settings.model_copy(
                    update={
                        "auth_credentials": [
                            i for i in settings.auth_credentials if i.user_id != "emp"
                        ]
                    }
                )

    hooks = c["policy"]._client.event_hooks["response"]
    hooks.append(revoke)
    try:
        response = await allocation_check(c, root, "emp")
    finally:
        hooks.remove(revoke)
    assert checks == 2
    matches = (response.status_code, response.json()) == (403, {"detail": "subject_inactive"})
    assert matches, "Evidence comparison failed"
    matches = await facts(c, root) == before
    assert matches, "Evidence comparison failed"


async def test_r9_corrupted_receipt_keeps_separate_reservation(procurement):
    from core.procurement.intake import license_usage

    c = procurement
    _, order, batch, _, original = await interrupted_batch(c, "after")
    key = original.headers["Idempotency-Key"]
    async with c["service"].connection() as conn:
        initial = (await license_usage(conn, c["tenant"], [order]))[order]
        assert (initial["occupied"], initial["reserved"]) == (2, 0)
        # Model an inconsistent stored receipt: the active effect has a different
        # receipt key, and the interrupted key has an invalid fingerprint.
        async with conn.transaction():
            changed = await conn.execute(
                "UPDATE mockcorp_receipts SET key=%s WHERE tenant=%s AND key=%s",
                ("other-binding-receipt", c["tenant"], key),
            )
            assert changed.rowcount == 1
            await conn.execute(
                "INSERT INTO mockcorp_receipts (tenant,key,fingerprint,status_code,response) "
                "SELECT tenant,%s,'corrupt',status_code,response FROM mockcorp_receipts "
                "WHERE tenant=%s AND key='other-binding-receipt'",
                (key, c["tenant"]),
            )
        usage = (await license_usage(conn, c["tenant"], [order]))[order]
    assert (usage["occupied"], usage["reserved"]) == (2, 1)
    matches = usage["reserved_sources"] == {"peer": {batch}}
    assert matches, "Evidence comparison failed"
    assert await available(c, order) == 0


async def test_r14_transactional_intake_conflict_does_not_call_opa(procurement):
    from apps.api.auth import subject_from_credential
    from core.procurement import intake

    c = procurement
    root, order = await paid_stock(c, assigned=["emp"])
    # A buyer who is already a team lead needs an explicit manager for procurement.
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE org_members SET is_lead=true,manager_id=NULL WHERE tenant=%s AND id='finance'",
            (c["tenant"],),
        )
        await conn.execute(
            "UPDATE org_members SET manager_id='finance' WHERE tenant=%s AND id='lead'",
            (c["tenant"],),
        )
    body = batch_body(order, ["peer"])
    del body["allocation_order_id"]
    created = await post(c, "/v1/procurement/requests", body, who="lead")
    assert created.is_success
    reservation = created.json()
    request_id = reservation["id"]
    approved = await decide(c, request_id, reservation["plan_hash"], "procurement", "finance")
    assert approved.is_success, approved.text
    await interrupted_worker(c, request_id)
    assert await available(c, order) == 1

    # Give HR real object visibility without making HR the reservation owner.
    settings = c["holder"][0]
    credentials = [
        item.model_copy(update={"roles": [*item.roles, "team_lead"]})
        if item.user_id == "hr"
        else item
        for item in settings.auth_credentials
    ]
    updated = settings.model_copy(update={"auth_credentials": credentials})
    hr = subject_from_credential(next(item for item in credentials if item.user_id == "hr"))
    before = await facts(c, root)
    request_facts = intake.ProcurementRequest.model_validate(body).facts_for_storage()
    service = c["service"]
    policy_calls = 0

    async def count_policy_call(_request):
        nonlocal policy_calls
        policy_calls += 1

    capacity_changed = "procurement_reuse_license_capacity_changed"
    hooks = c["policy"]._client.event_hooks["request"]
    hooks.append(count_policy_call)
    try:
        async with service.connection() as conn, conn.transaction():
            # Confirm uses a bound service; the explicit connection is a separate intake API.
            for used_service, options in (
                (service, {"connection": conn}),
                (service.on_connection(conn), {}),
            ):
                for subject, reason in (
                    (c["subjects"]["lead"], RECONCILIATION),
                    (hr, capacity_changed),
                ):
                    with pytest.raises(ApprovalError) as exc:
                        await intake.resolve(
                            used_service,
                            subject,
                            request_facts,
                            client=None,
                            base_url="",
                            bearer="",
                            **options,
                        )
                    matches = (exc.value.status, exc.value.detail) == (409, reason)
                    assert matches, "Transactional reservation conflict differed"
                    assert policy_calls == 0, "Transactional intake issued an OPA HTTP request"
    finally:
        hooks.remove(count_policy_call)

    c["holder"][0] = updated
    c["api"].state.settings = updated
    try:
        for who, status, reason in (("hr", 200, RECONCILIATION), ("peer", 404, capacity_changed)):
            visible = await c["client"].get(
                f"/v1/approval-requests/{request_id}", headers=auth(who)
            )
            assert visible.status_code == status
            rejected = await post(c, "/v1/procurement/requests", body, who=who)
            matches = (rejected.status_code, rejected.json().get("detail")) == (409, reason)
            assert matches, "Public reservation conflict differed from object visibility"
    finally:
        c["holder"][0] = settings
        c["api"].state.settings = settings
    matches = await facts(c, root) == before
    assert matches, "Rejected intake changed procurement evidence"


async def test_r14_verified_standalone_reuse_can_be_revised(procurement):
    c = procurement
    root, order = await paid_stock(c, quantity=2, assigned=["emp"])
    interrupted = await submit_reuse(c, order, "peer")
    request_id = interrupted["id"]
    approved = await decide(c, request_id, interrupted["plan_hash"], "procurement", "lead")
    assert approved.is_success
    entry = await interrupted_worker(c, request_id)
    assert await available(c, order) == 0
    before = await facts(c, root)

    path = f"/v1/procurement/requests/{request_id}/revise"
    body = batch_body(order, ["peer"])
    del body["allocation_order_id"]
    rejected = await post(c, path, body, who="hr")
    matches = (rejected.status_code, rejected.json().get("detail")) == (409, RECONCILIATION)
    assert matches, "Revision did not require reconciliation before verification"
    matches = await facts(c, root) == before
    assert matches, "The rejected revision changed procurement evidence"

    checked = await allocation_check(c, request_id, who="hr")
    assert checked.status_code == 200
    matches = checked.json()["verification"] == {
        "outcome": "verified_not_committed",
        "batch_request_id": request_id,
        "checked_steps": [entry["step_id"]],
    }
    assert matches, "Standalone reuse verification did not release the missing bind"
    assert await available(c, order) == 1

    async def supplier_bind_count():
        async with c["service"].connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT count(*) AS total FROM mockcorp_oplog WHERE tenant=%s "
                    "AND operation='money.bind_seat' AND NOT dry_run",
                    (c["tenant"],),
                )
            ).fetchone()
        return row["total"]

    binds_before = await supplier_bind_count()
    revised = await post(c, path, body, who="hr")
    assert revised.is_success
    successor = revised.json()
    child_id = successor["id"]
    approved = await decide(c, child_id, successor["plan_hash"], "procurement", "lead")
    assert approved.is_success
    await c["jobs"].run(child_id)
    delivered = await detail(c, child_id, "hr")
    assert delivered["status"] == "succeeded"
    deliveries = delivered["procurement_result"]["deliveries"]
    matches = [item["person_id"] for item in deliveries] == ["peer"]
    assert matches, "Revision did not deliver exactly one seat to the original recipient"

    after = await facts(c, root)
    assert_finances_unchanged(before, after)
    seats = after["supplier"]["seats"]
    matches = seats[deliveries[0]["seat_id"]]["order_id"] == order
    assert matches, "The delivered seat did not use the original order"
    assert await supplier_bind_count() == binds_before + 1
    matches = await binding_writes(c, entry["key"]) == []
    assert matches, "Revision resent the interrupted bind"
    assert await available(c, order) == 0


@pytest.mark.parametrize("committed", [False, True], ids=["missing", "committed"])
async def test_r14_refund_routes_by_verified_direct_allocation(procurement, committed):
    c = procurement
    root = await approved_direct_purchase(c, 1)
    entry = await interrupted_worker(c, root, committed=committed)
    [order] = (await detail(c, root, "hr"))["procurement_result"]["orders"]
    path = f"/v1/procurement/requests/{root}"
    body = {"order_id": order, "amount_cents": 5500, "reason": "Refund the original payment"}
    before = await facts(c, root)

    rejected = await post(c, f"{path}/refunds", body, who="hr")
    matches = (rejected.status_code, rejected.json().get("detail")) == (409, RECONCILIATION)
    assert matches, "Refund did not require reconciliation before verification"
    matches = await facts(c, root) == before
    assert matches, "The rejected refund changed procurement evidence"
    reviews = await c["client"].get(f"{path}/manual-reviews", headers=auth("hr"))
    matches = reviews.status_code == 200 and reviews.json()["items"] == []
    assert matches, "The rejected refund created a manual review"

    outcome = "verified_delivered" if committed else "verified_not_committed"
    checked = await allocation_check(c, root, who="hr")
    assert checked.status_code == 200
    matches = checked.json()["verification"] == {
        "outcome": outcome,
        "batch_request_id": root,
        "checked_steps": [entry["step_id"]],
    }
    assert matches, "Direct allocation did not settle to the expected outcome"
    reopened = await post(c, f"{path}/refunds", body, who="hr")
    assert reopened.status_code == 200
    result = reopened.json()
    reviews = await c["client"].get(f"{path}/manual-reviews", headers=auth("hr"))
    assert reviews.status_code == 200
    items = reviews.json()["items"]
    after = await facts(c, root)
    assert_finances_unchanged(before, after)

    if committed:
        reason = "activated_proration_or_supplier_dispute_requires_manual_review"
        matches = (result["status"], result["reason"]) == ("manual_review_required", reason)
        assert matches, "Verified activated seat did not enter manual refund review"
        matches = [(item["id"], item["reason"]) for item in items] == [(result["id"], reason)]
        assert matches, "The activated-seat manual review was not persisted"
        matches = after["requests"] == before["requests"]
        assert matches, "Manual review created a refund approval request"
    else:
        approval = await detail(c, result["id"], "hr")
        matches = (approval["business"]["business_type"], approval["status"]) == (
            "refund",
            "awaiting_approval",
        )
        assert matches, "Verified unactivated seat did not enter the normal refund approval flow"
        matches = any(
            relation["id"] == root and relation["kind"] == "refund"
            for relation in approval["procurement_relations"]
        )
        assert matches, "Refund approval was not linked to the original request"
        matches = items == []
        assert matches, "An unactivated seat within seven days created a manual review"


async def test_r9_independent_reservations_exhaust_free_capacity(procurement):
    c = procurement
    root, order = await paid_stock(c, quantity=3, assigned=["emp"])
    await confirm_peer(c)
    for who, recipient in (("peer", "peer"), ("hr", "lead")):
        body = batch_body(order, [recipient])
        del body["allocation_order_id"]
        created = await post(c, "/v1/procurement/requests", body, who=who)
        assert created.is_success
        row = created.json()
        assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).is_success
        entry = await interrupted_worker(c, row["id"])
        matches = await binding_writes(c, entry["key"]) == []
        assert matches, "Evidence comparison failed"
    view = await detail(c, root, "hr")
    result = view["procurement_result"]
    assert result["delivered_seats"] == 1
    assert result["pending_seats"] == 0
    assert result["status"] != "delivered"
    assert not result.get("pending_verification")
    assert view["allocation_scope"] == {
        "available": False,
        "reason": "procurement_reuse_license_capacity_changed",
    }
    assert await available(c, order) == 0


async def test_r10_cancelled_crash_parking_audit(procurement):
    c = procurement
    root = await approved_direct_purchase(c)
    entry = await interrupted_worker(c, root, park=False)
    cancelled = await c["client"].post(f"/v1/approval-requests/{root}/cancel", headers=auth("hr"))
    assert cancelled.is_success
    assert (await detail(c, root, "hr"))["status"] == "cancelled"
    matches = await allocation_audit(c) == []
    assert matches, "Evidence comparison failed"
    await c["jobs"].run(root)
    assert (await detail(c, root, "hr"))["status"] == "cancelled"
    parked = await history(c, root)
    matches = (parked["job_status"], parked["last_error"]) == ("blocked", STOPPED)
    assert matches, "Evidence comparison failed"
    expected = [
        {
            "request_id": root,
            "action": "procurement.allocation_parked",
            "payload": {"request_id": root, "reason": STOPPED},
        }
    ]
    matches = await allocation_audit(c) == expected
    assert matches, "Evidence comparison failed"
    matches = any(
        e["event_key"] == "stop:blocked:" + STOPPED for e in (await facts(c, root))["events"]
    )
    assert matches, "Evidence comparison failed"
    await c["jobs"].run(root)
    matches = await allocation_audit(c) == expected
    assert matches, "Evidence comparison failed"
    matches = await history(c, root) == parked
    assert matches, "Evidence comparison failed"
    matches = await binding_writes(c, entry["key"]) == []
    assert matches, "Evidence comparison failed"


async def test_r10_child_check_requires_root_payment(procurement):
    c = procurement
    root, order = await paid_stock(c, quantity=3, assigned=["emp"])
    await confirm_peer(c)
    body = batch_body(order, ["peer"])
    del body["allocation_order_id"]
    created = await post(c, f"/v1/procurement/requests/{root}/revise", body, who="hr")
    assert created.is_success
    child = created.json()
    batch = child["id"]
    assert (await decide(c, batch, child["plan_hash"], "procurement", "lead")).is_success
    entry = await interrupted_worker(c, batch)
    assert await available(c, order) == 1
    [payment] = [
        e
        for e in (await history(c, root))["journal"]["steps"]
        if e["operation"] == "money.create_order"
    ]
    async with c["service"].connection() as conn:
        deleted = await conn.execute(
            "DELETE FROM mockcorp_receipts WHERE tenant=%s AND key=%s",
            (c["tenant"], payment["key"]),
        )
        assert deleted.rowcount == 1
    before = {rid: {**await facts(c, rid), **await history(c, rid)} for rid in (root, batch)}
    checked = await allocation_check(c, batch)
    assert checked.status_code == 503
    matches = checked.json()["detail"] == "procurement_allocation_verification_unavailable"
    assert matches, "Evidence comparison failed"
    matches = {
        rid: {**await facts(c, rid), **await history(c, rid)} for rid in (root, batch)
    } == before
    assert matches, "Evidence comparison failed"
    assert await available(c, order) == 1
    matches = await binding_writes(c, entry["key"]) == []
    assert matches, "Evidence comparison failed"


@pytest.mark.parametrize("interruption", ["before", "after"])
@pytest.mark.parametrize("owner", ["hr", "peer"])
async def test_r11_history_respects_recipient_directory(procurement, interruption, owner):
    c = procurement
    root, order, batch, step, _ = await interrupted_batch(c, interruption, who=owner)
    viewers = ((owner, "小陈"), ("lead", "小陈"), ("plain_finance", "peer"))
    for who, name in viewers:
        directory = await c["client"].get("/v1/procurement/people", headers=auth(who))
        assert directory.status_code == 200
        visible = any(p["id"] == "peer" for p in directory.json()["items"])
        assert visible == (name == "小陈")
        view = await detail(c, root, who)
        [pending] = view["procurement_result"]["pending_verification"]
        assert pending["display_name"] == name
        assert "allocation_verifications" not in view["procurement_result"]
    response = await allocation_check(c, root, who=owner)
    assert response.is_success
    outcome = "verified_delivered" if interruption == "after" else "verified_not_committed"
    for who, name in viewers:
        view = await detail(c, root, who)
        assert view["procurement_result"]["allocation_verifications"] == [
            dict(
                person_id="peer",
                display_name=name,
                batch_request_id=batch,
                step_id=step,
                item_id="ci-seat",
                order_id=order,
                outcome=outcome,
            )
        ]


async def test_r11_ordinary_revision_last_seat_is_delivered(procurement):
    c = procurement
    root, order = await paid_stock(c, quantity=2, assigned=["emp"])
    await confirm_peer(c)
    body = batch_body(order, ["peer"])
    del body["allocation_order_id"]
    created = await post(c, f"/v1/procurement/requests/{root}/revise", body, who="hr")
    assert created.is_success
    row = created.json()
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).is_success
    await interrupted_worker(c, row["id"], committed=True)
    checked = await allocation_check(c, root)
    assert checked.is_success
    view = await detail(c, root, "hr")
    result = view["procurement_result"]
    assert (
        result["delivered_seats"],
        result["expected_seats"],
        result["pending_seats"],
        result["status"],
    ) == (2, 2, 0, "delivered")
    assert view["allocation_scope"] == {
        "available": False,
        "reason": "procurement_revision_already_replaced",
    }
    assert result["allocation_verifications"][0]["display_name"] == "小陈"


@pytest.mark.parametrize(
    "who,missing,closed_case,expected_status",
    [
        pytest.param("hr", None, False, 200, id="owner-with-create"),
        pytest.param("hr", "approval.create", False, 403, id="owner-with-only-recovery-pair"),
        pytest.param("security", None, False, 200, id="nonowner-with-both"),
        pytest.param("security", "approval.reconcile", False, 403, id="nonowner-without-reconcile"),
        pytest.param("security", "recovery.authorize", False, 403, id="nonowner-without-recovery"),
        pytest.param("hr", None, True, 409, id="manually-closed"),
    ],
)
async def test_r12_can_check_allocation_matches_object_authority(
    procurement, who, missing, closed_case, expected_status
):
    c = procurement
    root, _, batch, step, _ = await interrupted_batch(c, "after")
    if closed_case:
        await manually_close_allocation(c, batch)

    pair = ("approval.reconcile", "recovery.authorize")

    async def object_policy(response):
        query = json.loads(response.request.content)["input"]
        resource_id = query["resource"].get("id")
        if query["user"]["id"] != who or resource_id not in {root, batch}:
            return
        action = query["action"]
        # The real Rego roles grant the recovery pair together. Isolate each object denial.
        if action == missing and (who == "hr" or resource_id == batch):
            allow = False
        elif who == "hr" and action in pair:
            allow = True
        else:
            return
        await response.stream.aclose()
        response.stream = httpx.ByteStream(
            json.dumps({"result": {"allow": allow, "reason": "r12_object_policy"}}).encode()
        )

    provider_calls = []

    async def track(request):
        provider_calls.append((request.method, request.url.path))

    before = {**await facts(c, batch), **await history(c, batch)}
    policy_hooks = c["policy"]._client.event_hooks["response"]
    supplier_hooks = c["provider"].event_hooks["request"]
    if missing:
        policy_hooks.append(object_policy)
    supplier_hooks.append(track)
    try:
        if missing:
            subject = c["subjects"][who]
            if who == "hr":
                assert not await c["service"].permitted(subject, "approval.create", root)
                for action in pair:
                    assert await c["service"].permitted(subject, action, root)
                    assert await c["service"].permitted(subject, action, batch)
            else:
                for action in pair:
                    assert await c["service"].permitted(subject, action, root)
                    permitted = await c["service"].permitted(subject, action, batch)
                    assert permitted is (action != missing)
        for request_id in (root, batch):
            view = await detail(c, request_id, who)
            [pending] = view["procurement_result"]["pending_verification"]
            assert pending["step_id"] == step
            assert view["can_check_allocation"] is (expected_status == 200)
            assert "can_check_allocation" not in view["allocation_scope"]
        assert provider_calls == []
        checked = await allocation_check(c, root, who=who)
        assert checked.status_code == expected_status
    finally:
        supplier_hooks.remove(track)
        if missing:
            policy_hooks.remove(object_policy)

    if expected_status == 200:
        verify_checked(checked, batch, step, "verified_delivered", 2, 1)
        assert provider_calls == [("POST", RECEIPTS_PATH)]
    else:
        if closed_case:
            assert checked.json().get("detail") == "reconciliation_already_closed"
        assert provider_calls == []
        matches = {**await facts(c, batch), **await history(c, batch)} == before
        assert matches, "Evidence comparison failed"


@pytest.mark.parametrize("interruption", ["before", "after"])
async def test_r12_ordinary_revision_new_paid_item_check(procurement, interruption):
    c = procurement
    root, original_order = await paid_stock(c, assigned=["emp"])
    await confirm_peer(c)
    item = "observability-seat"
    quoted = await quote(c, item, 1, "hr")
    assert quoted.is_success
    priced = quoted.json()
    root_view = await detail(c, root, "hr")
    created = await post(
        c,
        f"/v1/procurement/requests/{root}/revise",
        {
            "text": "Revise to add observability",
            "purpose": "Observability tooling",
            "payment_proof": root_view["revision_scope"]["payment_proof"],
            "expected_total_cents": priced["total_cents"],
            "lines": [
                {"item_id": item, "quantity": 1, "quote": priced["quote"], "assignee_ids": ["peer"]}
            ],
        },
        who="hr",
    )
    assert created.is_success
    row = created.json()
    revision = row["id"]
    matches = not row["snapshot"]["procurement"].get("allocation_order_id")
    assert matches, "Evidence comparison failed"
    assert (await decide(c, revision, row["plan_hash"], "procurement", "lead")).is_success
    committed = interruption == "after"
    entry = await interrupted_worker(c, revision, committed=committed)
    journal = (await history(c, revision))["journal"]
    [payment] = [step for step in journal["steps"] if step["operation"] == "money.create_order"]
    matches = payment["status"] == "succeeded"
    assert matches, "Evidence comparison failed"
    paid_order = payment["result"]["id"]
    assert paid_order != original_order

    view = await detail(c, revision, "hr")
    assert view["can_check_allocation"] is True
    assert "can_check_allocation" not in view["allocation_scope"]
    assert view["allocation_scope"]["available"] is False
    [pending] = view["procurement_result"]["pending_verification"]
    assert pending == {
        "person_id": "peer",
        "display_name": "小陈",
        "batch_request_id": revision,
        "step_id": entry["step_id"],
        "item_id": item,
        "order_id": paid_order,
    }

    before = await facts(c, revision)
    calls = []

    async def track(request):
        calls.append((request.method, request.url.path))

    hooks = c["provider"].event_hooks["request"]
    hooks.append(track)
    try:
        checked = await allocation_check(c, revision)
    finally:
        hooks.remove(track)
    assert checked.status_code == 200
    outcome = "verified_delivered" if committed else "verified_not_committed"
    assert checked.json()["verification"] == {
        "outcome": outcome,
        "batch_request_id": revision,
        "checked_steps": [entry["step_id"]],
    }
    assert calls == [("POST", RECEIPTS_PATH)] * (1 if committed else 2)
    settled = await detail(c, revision, "hr")
    result = settled["procurement_result"]
    assert not result.get("pending_verification")
    assert result.get("pending_verification_seats", 0) == 0
    matches = result["allocation_verifications"] == [{**pending, "outcome": outcome}]
    assert matches, "Evidence comparison failed"
    assert not (settled.get("allocation_scope") or {}).get("available", False)
    assert (await detail(c, root, "hr"))["allocation_scope"]["available"] is False

    after = await facts(c, revision)
    matches = all(after[field] == before[field] for field in ("supplier", "receipts", "ledger"))
    assert matches, "Evidence comparison failed"
    body = batch_body(paid_order, ["peer"])
    body["lines"][0]["item_id"] = item
    for action in ("allocation-preview", "revise"):
        blocked = await post(c, f"/v1/procurement/requests/{revision}/{action}", body, who="hr")
        assert (blocked.status_code, blocked.json().get("detail")) == (
            409,
            "procurement_allocation_unique_order_required",
        )
    matches = await facts(c, revision) == after
    assert matches, "Evidence comparison failed"


async def test_r12_ordinary_revision_partial_delivery_keeps_pending_seats(procurement):
    c = procurement
    root, order = await paid_stock(c, quantity=3, assigned=["emp"])
    await confirm_peer(c)
    body = batch_body(order, ["peer"])
    del body["allocation_order_id"]
    created = await post(c, f"/v1/procurement/requests/{root}/revise", body, who="hr")
    assert created.is_success
    row = created.json()
    revision = row["id"]
    assert (await decide(c, revision, row["plan_hash"], "procurement", "lead")).is_success
    entry = await interrupted_worker(c, revision, committed=True)
    before = (await detail(c, root, "hr"))["procurement_result"]
    assert (before["delivered_seats"], before["pending_verification_seats"]) == (1, 1)
    checked = await allocation_check(c, root)
    assert checked.status_code == 200
    assert checked.json()["verification"] == {
        "outcome": "verified_delivered",
        "batch_request_id": revision,
        "checked_steps": [entry["step_id"]],
    }
    view = await detail(c, root, "hr")
    result = view["procurement_result"]
    assert (
        result["delivered_seats"],
        result["expected_seats"],
        result["pending_seats"],
        result.get("pending_verification_seats", 0),
        result["status"],
    ) == (2, 3, 1, 0, "partially_delivered")
    assert view["allocation_scope"] == {
        "available": False,
        "reason": "procurement_revision_already_replaced",
    }


@pytest.mark.parametrize(
    "interruption,expected_outcome,refund_status",
    [
        ("before", "verified_not_committed", "awaiting_approval"),
        ("after", "verified_delivered", "manual_review_required"),
    ],
)
async def test_r15_pending_child_allocation_blocks_parent_refund_until_verified(
    procurement, interruption, expected_outcome, refund_status
):
    c = procurement
    stock = await paid_stock(c)
    matches = not (await facts(c, stock[0]))["supplier"]["seats"]
    assert matches, "Expected paid stock with no assigned seats"

    root, order, child, _, _ = await interrupted_batch(c, interruption, stock=stock)
    assert (await detail(c, root, "hr"))["can_revise"] is False
    assert (await detail(c, child, "hr"))["can_revise"] is False
    before = await facts(c, root)
    path = f"/v1/procurement/requests/{root}/refunds"
    body = {"order_id": order, "amount_cents": 16500, "reason": "refund original payment"}

    blocked = await post(c, path, body, who="hr")
    assert (blocked.status_code, blocked.json().get("detail")) == (409, RECONCILIATION)
    matches = await facts(c, root) == before
    assert matches, "The rejected refund changed procurement evidence"

    checked = await allocation_check(c, root)
    assert checked.is_success
    assert checked.json()["verification"]["outcome"] == expected_outcome

    refund = await post(c, path, body, who="hr")
    assert refund.is_success
    result = refund.json()
    if refund_status == "awaiting_approval":
        assert (await detail(c, result["id"], "hr"))["status"] == refund_status
    else:
        assert result["status"] == refund_status
        assert result["reason"] == "activated_proration_or_supplier_dispute_requires_manual_review"


async def test_r15_pending_standalone_reuse_blocks_original_refund_and_preserves_replay(
    procurement,
):
    c = procurement
    root, order = await paid_stock(c)
    path = f"/v1/procurement/requests/{root}/refunds"
    body = {"order_id": order, "amount_cents": 16500, "reason": "refund original payment"}
    prior_key = "r15-prior-refund-key-001"
    prior = await post(c, path, body, who="hr", key=prior_key)
    assert prior.is_success
    prior_id = prior.json()["id"]
    assert (await detail(c, prior_id, "hr"))["status"] == "awaiting_approval"
    matches = (await facts(c, root))["supplier"]["orders"][order]["refunded_cents"] == 0
    assert matches, "The unapproved request refunded the original payment"

    reuse = await submit_reuse(c, order, "peer")
    standalone = reuse["id"]
    assert (await decide(c, standalone, reuse["plan_hash"], "procurement", "lead")).is_success
    await interrupted_worker(c, standalone)

    blocked = await post(c, path, body, who="hr")
    assert (blocked.status_code, blocked.json().get("detail")) == (409, RECONCILIATION)
    replay = await post(c, path, body, who="hr", key=prior_key)
    assert replay.status_code == 200
    assert replay.json()["id"] == prior_id

    checked = await allocation_check(c, standalone)
    assert checked.is_success
    assert checked.json()["verification"]["outcome"] == "verified_not_committed"
    refund = await post(c, path, body, who="hr")
    assert refund.is_success
    refund_id = refund.json()["id"]
    assert refund_id != prior_id
    assert (await detail(c, refund_id, "hr"))["status"] == "awaiting_approval"


async def test_r15_can_revise_projection_matches_backend_eligibility(procurement):
    c = procurement
    _, order = await paid_stock(c)
    reuse = await submit_reuse(c, order, "peer")
    standalone = reuse["id"]
    assert (await detail(c, standalone, "hr"))["can_revise"] is True
    assert (await detail(c, standalone, "lead"))["can_revise"] is False

    assert (await decide(c, standalone, reuse["plan_hash"], "procurement", "lead")).is_success
    await interrupted_worker(c, standalone)
    assert (await detail(c, standalone, "hr"))["can_revise"] is False

    checked = await allocation_check(c, standalone)
    assert checked.is_success
    assert checked.json()["verification"]["outcome"] == "verified_not_committed"
    unavailable_scope = {
        "available": False,
        "reason": "procurement_allocation_unique_order_required",
    }
    view = await detail(c, standalone, "hr")
    assert view["can_revise"] is True
    assert view["allocation_scope"] == unavailable_scope

    body = batch_body(order, ["peer"])
    del body["allocation_order_id"]
    revised = await post(c, f"/v1/procurement/requests/{standalone}/revise", body, who="hr")
    assert revised.is_success
    assert (await detail(c, standalone, "hr"))["can_revise"] is False

    # Keep the two-SKU purchase independent of the existing CI seat stock.
    await confirm_peer(c)
    created = await submit(
        c,
        [("design-seat", 1), ("observability-seat", 1)],
        who="hr",
        expected=334900,
        assignee_ids=["peer"],
    )
    assert created.is_success, created.json().get("detail")
    original = created.json()
    multi_root = original["id"]
    assert (await decide(c, multi_root, original["plan_hash"], "procurement", "lead")).is_success
    binds = 0

    async def interrupt_second_bind(request):
        nonlocal binds
        if request.method == "POST" and request.url.path == "/v1/money/seats":
            binds += 1
            if binds == 2:
                raise httpx.ReadTimeout("second binding interrupted", request=request)

    hooks = c["provider"].event_hooks["request"]
    hooks.append(interrupt_second_bind)
    try:
        await c["jobs"].run(multi_root)
    finally:
        hooks.remove(interrupt_second_bind)
    assert binds == 2

    view = await detail(c, multi_root, "hr")
    assert view["can_revise"] is False
    assert view["procurement_result"]["pending_verification_seats"] == 1
    checked = await allocation_check(c, multi_root)
    assert checked.is_success
    assert checked.json()["verification"]["outcome"] == "verified_not_committed"
    view = await detail(c, multi_root, "hr")
    assert view["can_revise"] is False
    assert view["allocation_scope"] == unavailable_scope

    orders = view["procurement_result"]["orders"]
    assert len(orders) == 2
    supplier_orders = (await facts(c, multi_root))["supplier"]["orders"]
    body["lines"] = [
        {
            "item_id": supplier_orders[oid]["item"],
            "quantity": 1,
            "reuse_order_id": oid,
            "assignee_ids": ["peer"],
        }
        for oid in orders
    ]
    blocked = await post(c, f"/v1/procurement/requests/{multi_root}/revise", body, who="hr")
    assert (blocked.status_code, blocked.json().get("detail")) == (409, RECONCILIATION)


@pytest.mark.parametrize("committed", [False, True], ids=["not-committed", "committed"])
async def test_r16_precreated_refund_execution_blocked_while_allocation_pending(
    procurement, committed
):
    import asyncio

    import psycopg
    from core.graph import stages
    from core.tools.provider_auth import _CurrentPolicy, _ReadConnection
    from core.tools.stage_provider import approvals_for
    from psycopg.rows import dict_row

    c = procurement
    root, order = await paid_stock(c)
    path = f"/v1/procurement/requests/{root}/refunds"
    body = {"order_id": order, "amount_cents": 16500, "reason": "refund original payment"}
    created = await post(c, path, body, who="hr")
    assert created.is_success
    refund = created.json()
    rid = refund["id"]
    assert (await decide(c, rid, refund["plan_hash"], "procurement", "lead")).is_success
    await c["jobs"].run(rid)
    view = await detail(c, rid, "hr")
    assert (view["status"], view["current_gate"]) == ("awaiting_approval", "finance")
    matches = (await facts(c, root))["supplier"]["orders"][order]["refunded_cents"] == 0
    assert matches, "The procurement confirmation refunded the original payment"

    reuse = await submit_reuse(c, order, "peer")
    sid = reuse["id"]
    assert (await decide(c, sid, reuse["plan_hash"], "procurement", "lead")).is_success
    await interrupted_worker(c, sid, committed=committed)

    assert (await decide(c, rid, refund["plan_hash"], "finance", "finance")).is_success
    before = await facts(c, root)
    settings = c["holder"][0]

    def verify_under_supplier_lock():
        with (
            psycopg.connect(settings.database_url, row_factory=dict_row) as conn,
            httpx.Client(trust_env=False) as client,
        ):
            locked = conn.execute(
                "SELECT 1 FROM mockcorp_state WHERE tenant=%s FOR UPDATE", (c["tenant"],)
            ).fetchone()
            matches = locked is not None
            assert matches, "The supplier state lock was not acquired"
            row = conn.execute("SELECT * FROM approval_requests WHERE id=%s", (rid,)).fetchone()
            gate = conn.execute(
                "SELECT * FROM approval_gates WHERE request_id=%s AND gate_id='finance'", (rid,)
            ).fetchone()
            svc = approvals_for(settings, _CurrentPolicy(settings, client))
            grant = svc.cipher.open_grant(
                gate["credential"],
                tenant=row["tenant"],
                request_id=row["id"],
                plan_hash=row["plan_hash"],
            )
            asyncio.run(
                stages.verify_runtime(
                    svc, _ReadConnection(conn), row, gate, grant, supplier_validation=True
                )
            )

    with pytest.raises(ApprovalError) as exc:
        await asyncio.to_thread(verify_under_supplier_lock)
    assert (exc.value.status, exc.value.detail) == (409, RECONCILIATION)

    await c["jobs"].run(rid)
    view = await detail(c, rid, "hr")
    assert (view["status"], view["waiting_reason"]) == ("blocked", RECONCILIATION)
    after = await facts(c, root)
    matches = after["supplier"]["orders"][order]["refunded_cents"] == 0
    assert matches, "The worker refunded the original payment while allocation was pending"
    matches = all(after[field] == before[field] for field in ("supplier", "ledger", "receipts"))
    assert matches, "Blocked refund execution changed procurement evidence"

    checked = await allocation_check(c, sid)
    assert checked.status_code == 200
    outcome = "verified_delivered" if committed else "verified_not_committed"
    assert checked.json()["verification"]["outcome"] == outcome

    fresh = await post(c, path, body, who="hr")
    assert fresh.is_success
    result = fresh.json()
    if committed:
        assert result["status"] == "manual_review_required"
        assert result["reason"] == "activated_proration_or_supplier_dispute_requires_manual_review"
    else:
        assert result["id"] != rid
        assert (await detail(c, result["id"], "hr"))["status"] == "awaiting_approval"


async def test_r16_can_revise_requires_approval_create_permission(procurement):
    c = procurement
    _, order = await paid_stock(c)
    reuse = await submit_reuse(c, order, "peer")
    sid = reuse["id"]
    assert (await detail(c, sid, "hr"))["can_revise"] is True

    settings = c["holder"][0]
    api_settings = c["api"].state.settings
    demoted = settings.model_copy(
        update={
            "auth_credentials": [
                credential.model_copy(update={"role": "intern", "roles": [], "capabilities": []})
                if credential.user_id == "hr"
                else credential
                for credential in settings.auth_credentials
            ]
        }
    )
    body = batch_body(order, ["peer"])
    del body["allocation_order_id"]
    try:
        c["holder"][0] = demoted
        c["api"].state.settings = demoted
        response = await c["client"].get(f"/v1/approval-requests/{sid}", headers=auth("hr"))
        assert response.status_code == 200
        view = response.json()
        assert view["can_revise"] is False

        rejected = await post(c, f"/v1/procurement/requests/{sid}/revise", body, who="hr")
        assert rejected.status_code == 403
    finally:
        c["holder"][0] = settings
        c["api"].state.settings = api_settings

    assert (await detail(c, sid, "hr"))["can_revise"] is True


async def test_r18_refundable_orders_tracks_external_pending_reservation_without_disclosure(
    procurement,
):
    c = procurement
    root, order = await paid_stock(c)
    assert (await detail(c, root, "hr"))["refundable_orders"] == [order]
    assert (await detail(c, root, "finance"))["refundable_orders"] == [order]
    assert (await detail(c, root, "lead"))["refundable_orders"] == []

    reuse = await submit_reuse(c, order, "peer")
    sid = reuse["id"]
    assert (await decide(c, sid, reuse["plan_hash"], "procurement", "lead")).is_success
    await interrupted_worker(c, sid)

    view = await detail(c, root, "hr")
    assert view["refundable_orders"] == []
    assert view["procurement_result"].get("pending_verification", []) == []
    assert (await detail(c, root, "finance"))["refundable_orders"] == []

    checked = await allocation_check(c, sid)
    assert checked.status_code == 200
    assert checked.json()["verification"]["outcome"] == "verified_not_committed"
    assert (await detail(c, root, "hr"))["refundable_orders"] == [order]
    assert (await detail(c, root, "finance"))["refundable_orders"] == [order]


async def test_r19_refundable_orders_checks_create_receipt_balance_and_keeps_manual_review(
    procurement,
):
    c = procurement
    root, order = await paid_stock(c, quantity=2, assigned=["emp"])
    assert (await detail(c, root, "hr"))["refundable_orders"] == [order]
    path = f"/v1/procurement/requests/{root}/refunds"
    body = {"order_id": order, "amount_cents": 1, "reason": "refund original payment"}
    manual = await post(c, path, body, who="hr")
    assert manual.is_success
    assert manual.json()["status"] == "manual_review_required"
    assert (
        manual.json()["reason"] == "activated_proration_or_supplier_dispute_requires_manual_review"
    )

    settings = c["holder"][0]
    api_settings = c["api"].state.settings
    demoted = settings.model_copy(
        update={
            "auth_credentials": [
                credential.model_copy(update={"role": "intern", "roles": [], "capabilities": []})
                if credential.user_id == "hr"
                else credential
                for credential in settings.auth_credentials
            ]
        }
    )
    try:
        c["holder"][0] = c["api"].state.settings = demoted
        response = await c["client"].get(f"/v1/approval-requests/{root}", headers=auth("hr"))
        assert response.status_code == 200
        assert response.json()["refundable_orders"] == []
        rejected = await post(c, path, body, who="hr")
        assert rejected.status_code == 403
    finally:
        c["holder"][0] = settings
        c["api"].state.settings = api_settings

    assert (await detail(c, root, "hr"))["refundable_orders"] == [order]
    async with c["service"].connection() as conn:
        changed = await conn.execute(
            "UPDATE mockcorp_state SET state=jsonb_set(state,ARRAY['orders',%s,'refunded_cents'], "
            "state->'orders'->%s->'total_cents') WHERE tenant=%s AND state->'orders' ? %s",
            (order, order, c["tenant"], order),
        )
        matches = changed.rowcount == 1
        assert matches, "Evidence comparison failed"
    assert (await detail(c, root, "hr"))["refundable_orders"] == []
    rejected = await post(c, path, body, who="hr")
    assert rejected.status_code == 409
    assert rejected.json()["detail"] == "refund_exceeds_payment"

    root, order = await paid_stock(c)
    assert (await detail(c, root, "hr"))["refundable_orders"] == [order]
    path = f"/v1/procurement/requests/{root}/refunds"
    body = {**body, "order_id": order}
    async with c["service"].connection() as conn:
        changed = await conn.execute(
            "UPDATE mockcorp_receipts SET key='r19-mismatched-payment' WHERE tenant=%s "
            "AND response->>'operation'='money.create_order' AND response->'result'->>'id'=%s",
            (c["tenant"], order),
        )
        matches = changed.rowcount == 1
        assert matches, "Evidence comparison failed"
    assert (await detail(c, root, "hr"))["refundable_orders"] == []
    rejected = await post(c, path, body, who="hr")
    assert rejected.status_code == 409
    assert rejected.json()["detail"] == "procurement_original_payment_changed"

    async with c["service"].connection() as conn:
        deleted = await conn.execute(
            "DELETE FROM mockcorp_receipts WHERE tenant=%s AND key='r19-mismatched-payment'",
            (c["tenant"],),
        )
        matches = deleted.rowcount == 1
        assert matches, "Evidence comparison failed"
    assert (await detail(c, root, "hr"))["refundable_orders"] == []
    rejected = await post(c, path, body, who="hr")
    assert rejected.status_code == 409
    assert rejected.json()["detail"] == "procurement_original_payment_receipt_required"


async def test_r18_can_revise_fails_closed_when_retained_order_currency_mismatches(procurement):
    c = procurement
    root, order = await paid_stock(c, quantity=2, assigned=["emp"])
    view = await detail(c, root, "hr")
    assert view["can_revise"] is True
    body = batch_body(order, ["peer"], payment_proof=view["revision_scope"]["payment_proof"])
    del body["allocation_order_id"]

    async with c["service"].connection() as conn:
        changed = await conn.execute(
            "UPDATE mockcorp_state SET state=jsonb_set(state,ARRAY['orders',%s,'currency'],%s) "
            "WHERE tenant=%s AND state->'orders'->%s->>'currency'='CNY'",
            (order, Jsonb("USD"), c["tenant"], order),
        )
        matches = changed.rowcount == 1
        assert matches, "Evidence comparison failed"

    view = await detail(c, root, "hr")
    assert view["can_revise"] is False
    assert view["revision_scope"]["available"] is False
    rejected = await post(c, f"/v1/procurement/requests/{root}/revise", body, who="hr")
    assert rejected.status_code == 409
    assert rejected.json()["detail"] == "procurement_retained_effect_changed"


async def test_r18_pending_seats_projects_actual_free_capacity_with_external_reuse(procurement):
    c = procurement
    root, order = await paid_stock(c, quantity=4, assigned=["emp"])
    reuse = await submit_reuse(c, order, "lead")
    sid = reuse["id"]
    assert (await decide(c, sid, reuse["plan_hash"], "procurement", "lead")).is_success
    await c["jobs"].run(sid)
    assert (await detail(c, sid, "hr"))["status"] == "succeeded"

    _, _, batch, step, _ = await interrupted_batch(c, "before", stock=(root, order))
    view = await detail(c, root, "hr")
    result = view["procurement_result"]
    assert result["delivered_seats"] == 1
    assert result["pending_verification_seats"] == 1
    assert result["pending_seats"] == 1

    verify_checked(await allocation_check(c, root), batch, step, "verified_not_committed", 1, 2)


async def test_r20_ordinary_legacy_replacement_without_t15_check_keeps_root_delivered_zero(
    procurement,
):
    c = procurement
    root, order = await paid_stock(c)
    body = batch_body(order, ["emp"])
    del body["allocation_order_id"]
    created = await post(c, f"/v1/procurement/requests/{root}/revise", body, who="hr")
    assert created.is_success
    replacement = created.json()
    child = replacement["id"]
    assert (await decide(c, child, replacement["plan_hash"], "procurement", "lead")).is_success
    matches = await drive(c, child) == "succeeded"
    assert matches, "Evidence comparison failed"

    view = await detail(c, root, "hr")
    result = view["procurement_result"]
    matches = result["delivered_seats"] == 0 and result["deliveries"] == []
    assert matches, "Evidence comparison failed"
    assert view["allocation_scope"] == {
        "available": False,
        "reason": "procurement_revision_already_replaced",
    }


@pytest.mark.parametrize("mode", ["child_batch", "direct_purchase"])
async def test_r20_sequential_partial_refunds_succeed_after_verified_not_committed(
    procurement, mode
):
    c = procurement
    if mode == "child_batch":
        root, order, batch, step, _ = await interrupted_batch(
            c, "before", stock=await paid_stock(c)
        )
        quantity = 3
    else:
        root = batch = await approved_direct_purchase(c)
        bind = await interrupted_worker(c, root, committed=False)
        step = bind["step_id"]
        [order] = (await detail(c, root, "hr"))["procurement_result"]["orders"]
        quantity = 2
    verify_checked(
        await allocation_check(c, root), batch, step, "verified_not_committed", 0, quantity
    )

    async def refund_once():
        path = f"/v1/procurement/requests/{root}/refunds"
        body = {"order_id": order, "amount_cents": 5500, "reason": "refund one unopened seat"}
        created = await post(c, path, body, who="hr")
        assert created.is_success
        refund = created.json()
        refund_id = refund["id"]
        approvers = {"procurement": "lead", "finance": "finance"}
        for gate in (await detail(c, refund_id, "hr"))["gates"]:
            name = gate["gate_id"]
            assert (
                await decide(c, refund_id, refund["plan_hash"], name, approvers[name])
            ).is_success
            await c["jobs"].run(refund_id)
        matches = await drive(c, refund_id) == "succeeded"
        assert matches, "Evidence comparison failed"

    await refund_once()
    matches = (await facts(c, root))["supplier"]["orders"][order]["refunded_cents"] == 5500
    assert matches, "Evidence comparison failed"
    view = await detail(c, root, "hr")
    assert view["refundable_orders"] == [order]
    assert not view["procurement_result"].get("pending_verification")
    assert view["allocation_scope"]["available"] is False

    await refund_once()
    matches = (await facts(c, root))["supplier"]["orders"][order]["refunded_cents"] == 11000
    assert matches, "Evidence comparison failed"


@pytest.mark.parametrize("committed", [False, True], ids=["missing", "committed"])
async def test_r21_ordinary_replacement_only_projects_explicitly_verified_seats(
    procurement, committed
):
    c = procurement
    root, order = await paid_stock(c, quantity=3)
    await confirm_peer(c)
    body = batch_body(order, ["emp", "peer"])
    del body["allocation_order_id"]
    created = await post(c, f"/v1/procurement/requests/{root}/revise", body, who="hr")
    assert created.is_success
    revision = created.json()
    batch = revision["id"]
    assert (await decide(c, batch, revision["plan_hash"], "procurement", "lead")).is_success

    attempts, replies = [], []

    async def track(request):
        if request.method == "POST" and request.url.path == "/v1/money/seats":
            attempts.append(request)
            if len(attempts) == 2 and not committed:
                raise httpx.ReadTimeout("second binding interrupted", request=request)

    async def lose_response(response):
        if response.request in attempts:
            replies.append(response.status_code)
            if len(replies) == 2:
                raise httpx.ReadTimeout("second binding reply lost", request=response.request)

    hooks = c["provider"].event_hooks
    hooks["request"].append(track)
    hooks["response"].append(lose_response)
    try:
        await c["jobs"].run(batch)
        assert len(attempts) == 2
        assert replies == ([201, 201] if committed else [201])
        before = await facts(c, root)
        result = (await detail(c, root, "hr"))["procurement_result"]
        assert (result["delivered_seats"], result["deliveries"]) == (0, [])
        assert result["pending_seats"] == 1
        [pending] = result["pending_verification"]
        assert (pending["person_id"], pending["batch_request_id"]) == ("peer", batch)
        checked = await allocation_check(c, root)
        assert checked.status_code == 200
        assert len(attempts) == 2
    finally:
        hooks["request"].remove(track)
        hooks["response"].remove(lose_response)

    outcome = "verified_delivered" if committed else "verified_not_committed"
    assert checked.json()["verification"] == {
        "outcome": outcome,
        "batch_request_id": batch,
        "checked_steps": [pending["step_id"]],
    }
    result = (await detail(c, root, "hr"))["procurement_result"]
    assert result["delivered_seats"] == int(committed)
    assert [d["person_id"] for d in result["deliveries"]] == (["peer"] if committed else [])
    assert not result.get("pending_verification")
    assert result["allocation_verifications"] == [{**pending, "outcome": outcome}]
    after = await facts(c, root)
    matches = all(after[field] == before[field] for field in ("supplier", "receipts", "ledger"))
    assert matches, "Checking the replacement changed supplier or financial evidence"


@pytest.mark.parametrize("change", ["retire-wallet-link", "deactivate-supplier-user"])
async def test_r21_allocation_recipient_name_requires_current_directory_visibility(
    procurement, change
):
    c = procurement
    root, _, _, _, _ = await interrupted_batch(c, "before")

    async def visible_peers():
        response = await c["client"].get("/v1/procurement/people", headers=auth("hr"))
        assert response.status_code == 200
        return [p["display_name"] for p in response.json()["items"] if p["id"] == "peer"]

    assert await visible_peers() == ["小陈"]
    async with c["service"].connection() as conn:
        if change == "retire-wallet-link":
            changed = await conn.execute(
                "UPDATE asset_account_links SET status='retired',version=version+1 "
                "WHERE tenant=%s AND system='money' AND person_id='peer' AND status='confirmed'",
                (c["tenant"],),
            )
        else:
            changed = await conn.execute(
                "UPDATE mockcorp_state s SET state=jsonb_set(s.state,"
                "ARRAY['users',a.identity_user_id,'active'],'false'::jsonb,false) "
                "FROM asset_account_links l JOIN mockcorp_accounts a "
                "USING (tenant,system,external_id) "
                "WHERE s.tenant=l.tenant AND l.tenant=%s AND l.system='money' "
                "AND l.person_id='peer' AND l.status='confirmed' "
                "AND s.state->'users'->a.identity_user_id->'active'='true'::jsonb",
                (c["tenant"],),
            )
        matches = changed.rowcount == 1
        assert matches, "The directory visibility fixture did not change"

    assert await visible_peers() == []
    result = (await detail(c, root, "hr"))["procurement_result"]
    [pending] = result["pending_verification"]
    assert (pending["person_id"], pending["display_name"]) == ("peer", "peer")
    checked = await allocation_check(c, root)
    assert checked.status_code == 200
    result = (await detail(c, root, "hr"))["procurement_result"]
    assert not result.get("pending_verification")
    assert result["allocation_verifications"] == [{**pending, "outcome": "verified_not_committed"}]


@pytest.mark.parametrize("phase", ["worker-preflight", "supplier-commit"])
async def test_r21_refund_rejects_currency_drift_at_every_boundary(procurement, phase):
    c = procurement
    root, order = await paid_stock(c)
    path = f"/v1/procurement/requests/{root}/refunds"
    body = {"order_id": order, "amount_cents": 5500, "reason": "refund one unopened seat"}
    reason = "procurement_original_payment_changed"
    assert (await detail(c, root, "hr"))["refundable_orders"] == [order]
    created = await post(c, path, body, who="hr")
    assert created.is_success
    refund = created.json()
    rid = refund["id"]
    assert (await decide(c, rid, refund["plan_hash"], "procurement", "lead")).is_success
    await c["jobs"].run(rid)
    assert (await detail(c, rid, "hr"))["current_gate"] == "finance"
    assert (await decide(c, rid, refund["plan_hash"], "finance", "finance")).is_success
    before = await facts(c, root)

    async def change_currency(conn):
        changed = await conn.execute(
            "UPDATE mockcorp_state SET state=jsonb_set(state,ARRAY['orders',%s,'currency'],%s) "
            "WHERE tenant=%s AND state->'orders'->%s->>'currency'='CNY'",
            (order, Jsonb("USD"), c["tenant"], order),
        )
        matches = changed.rowcount == 1
        assert matches, "The refund fixture did not change currency"

    supplier_replies = []

    async def capture(response):
        if response.request.method == "POST" and response.request.url.path == "/v1/money/refunds":
            await response.aread()
            supplier_replies.append((response.status_code, response.json()))

    hooks = c["provider"].event_hooks["response"]
    hooks.append(capture)
    try:
        if phase == "worker-preflight":
            async with c["service"].connection() as conn:
                await change_currency(conn)
            await c["jobs"].run(rid)
            view = await detail(c, rid, "hr")
            assert (view["status"], view["waiting_reason"]) == ("blocked", reason)
            assert supplier_replies == []
        else:
            worker = None
            try:
                async with c["service"].connection() as conn, conn.transaction():
                    await conn.execute(
                        "SELECT 1 FROM mockcorp_state WHERE tenant=%s FOR UPDATE", (c["tenant"],)
                    )
                    worker = create_task(c["jobs"].run(rid))
                    # Wait past supplier preflight, at the state lock for the actual write.
                    await wait_for_blocked(conn, "SELECT state FROM mockcorp_state WHERE tenant")
                    await change_currency(conn)
            finally:
                if worker is not None:
                    await worker
            [(status, data)] = supplier_replies
            assert (status, data["error"]["code"]) == (409, reason)
    finally:
        hooks.remove(capture)

    after = await facts(c, root)
    matches = after["supplier"]["orders"][order] == {
        **before["supplier"]["orders"][order],
        "currency": "USD",
    } and all(after[field] == before[field] for field in ("ledger", "receipts"))
    assert matches, "The currency check allowed a refund to change the order, receipt or ledger"
    assert (await detail(c, root, "hr"))["refundable_orders"] == []
    rejected = await post(c, path, body, who="hr")
    assert (rejected.status_code, rejected.json().get("detail")) == (409, reason)
    matches = await facts(c, root) == after
    assert matches, "The rejected refund submission changed procurement evidence"
