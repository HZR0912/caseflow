import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from core.errors import ApprovalError
from core.procurement.operations import operation_id
from psycopg.types.json import Jsonb

from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_completion_integration import post
from tests.test_p7_operations_integration import facts
from tests.test_p7_procurement_integration import decide, detail, drive, procurement, quote, submit

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def test_original_request_tracks_two_batches_on_one_paid_order(procurement):
    c = procurement
    purchase = await submit(c, [("ci-seat", 3)], who="hr", expected=16500)
    assert purchase.status_code == 200, purchase.text
    original = purchase.json()
    root = original["id"]
    approved = await decide(c, root, original["plan_hash"], "procurement", "lead")
    assert approved.is_success, approved.text
    assert await drive(c, root) == "blocked"
    bought = (await detail(c, root, "hr"))["procurement_result"]
    [order] = bought["orders"]
    assert (bought["delivered_seats"], bought["expected_seats"]) == (0, 3)
    assert bought["pending_seats"] == 3
    delivered_ids = set()
    before = await facts(c, root)
    source = original
    for count, person in enumerate(("emp", "peer"), 1):
        body = batch_body(order, [person], purpose="研发工具采购")
        assigned = await post(c, f"/v1/procurement/requests/{root}/revise", body, who="hr")
        assert assigned.is_success, assigned.text
        batch = assigned.json()
        waiting = (await detail(c, root, "hr"))["procurement_result"]
        assert set(waiting["seat_ids"]) == delivered_ids
        assert waiting["pending_seats"] == 4 - count
        approved = await decide(c, batch["id"], batch["plan_hash"], "procurement", "lead")
        assert approved.is_success, approved.text
        await drive(c, batch["id"])
        after = await facts(c, root)
        assert after["supplier"]["orders"] == before["supplier"]["orders"]
        assert after["supplier"]["balance_cents"] == before["supplier"]["balance_cents"]
        assert after["ledger"] == before["ledger"]
        previous = {r["key"]: r for r in before["receipts"]}
        current = {r["key"]: r for r in after["receipts"]}
        assert all(current[k] == v for k, v in previous.items())
        [key] = current.keys() - previous.keys()
        receipt = current[key]
        assert receipt["status_code"] == 201
        assert receipt["response"]["operation"] == "money.bind_seat"
        assert receipt["response"]["result"]["order_id"] == order
        view = (await detail(c, root, "hr"))["procurement_result"]
        assert (view["delivered_seats"], view["expected_seats"], view["pending_seats"]) == (
            count,
            3,
            3 - count,
        )
        delivered_ids.add(receipt["response"]["result"]["id"])
        assert set(view["seat_ids"]) == {s["seat_id"] for s in view["deliveries"]} == delivered_ids
        assert (person, key) in {(r["person_id"], r["receipt_key"]) for r in view["deliveries"]}
        assert view["status"] == "partially_delivered"
        assert batch["snapshot"]["procurement"]["allocation_order_id"] == order
        assert batch["snapshot"]["procurement"]["source_revision"]["parent_id"] == source["id"]
        source = batch
        before = after


async def test_multiple_paid_orders_are_read_only_for_allocation_but_not_legacy_review(procurement):
    c = procurement
    purchase = await submit(c, [("ci-seat", 2), ("design-seat", 2)], who="hr", expected=530800)
    assert purchase.is_success, purchase.text
    root = purchase.json()["id"]
    for gate, actor in (("procurement", "lead"), ("finance", "finance")):
        assert (await decide(c, root, purchase.json()["plan_hash"], gate, actor)).is_success
        await drive(c, root)
    scope = (await detail(c, root, "hr"))["revision_scope"]
    assert len(scope["orders"]) == 2
    order = next(o["order_id"] for o in scope["orders"] if o["item_id"] == "ci-seat")
    body = {
        "text": "分配",
        "purpose": "研发",
        "expected_total_cents": 0,
        "payment_proof": scope["payment_proof"],
        "lines": [
            {"item_id": "ci-seat", "quantity": 1, "reuse_order_id": order, "assignee_ids": ["emp"]}
        ],
    }
    before = await facts(c, root)
    await rejected_batch(
        c,
        root,
        {**body, "allocation_order_id": order},
        409,
        "procurement_allocation_unique_order_required",
    )
    path = f"/v1/procurement/requests/{root}/revise"
    partial = {k: v for k, v in body.items() if k != "payment_proof"}
    missing = await post(c, path, partial, who="hr")
    assert (missing.status_code, missing.json()["detail"]) == (409, "procurement_payment_changed")
    assert await facts(c, root) == before
    key = "legacy-multi-review"
    legacy = await post(c, path, body, who="hr", key=key)
    assert legacy.status_code == 200, legacy.text
    committed = await facts(c, root)
    replay = await post(c, path, body, who="hr", key=key)
    assert replay.status_code == 200 and replay.json()["id"] == legacy.json()["id"]
    mismatch = await post(c, path, {**body, "allocation_order_id": order}, who="hr", key=key)
    assert (mismatch.status_code, mismatch.json()["detail"]) == (
        409,
        "procurement_operation_key_conflict",
    )
    assert await facts(c, root) == committed


async def create_batch(c, root, body):
    response = await post(c, f"/v1/procurement/requests/{root}/revise", body, who="hr")
    assert response.is_success, response.text
    return response.json()


async def deliver_batch(c, root, body):
    row = await create_batch(c, root, body)
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).is_success
    assert await drive(c, row["id"]) == "succeeded"
    return row["id"]


@pytest.mark.parametrize("entry", ["original", "reuse"])
async def test_embedded_order_id_must_match_addressed_order(procurement, entry):
    c = procurement
    root, order = await paid_stock(c)
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE mockcorp_state SET state=jsonb_set(state,ARRAY['orders',%s,'id'],%s) "
            "WHERE tenant=%s",
            (order, Jsonb("another-order"), c["tenant"]),
        )
    body = batch_body(order, ["emp"])
    if entry == "original":
        await rejected_batch(c, root, body, 409, "procurement_retained_effect_changed")
    else:
        del body["allocation_order_id"]
        before = await facts(c, root)
        r = await post(c, "/v1/procurement/requests", body, who="hr")
        assert (r.status_code, r.json().get("detail")) == (
            409,
            "procurement_reuse_license_unqualified",
        )
        assert await facts(c, root) == before


async def test_legacy_replacement_is_not_allocation_provenance(procurement):
    c = procurement
    root, order = await paid_stock(c)
    replacement = batch_body(order, ["emp"])
    del replacement["allocation_order_id"]
    await deliver_batch(c, root, replacement)
    reason = "procurement_revision_already_replaced"
    view = await detail(c, root, "hr")
    assert view["allocation_scope"] == {"available": False, "reason": reason}
    await rejected_batch(c, root, batch_body(order, ["peer"]), 409, reason)


@pytest.mark.parametrize("review", ["a" * 64, None], ids=["token", "explicit-null"])
@pytest.mark.parametrize("action", ["allocation-preview", "revise"])
async def test_review_without_order_cannot_fall_back_to_legacy_revision(
    procurement, action, review
):
    c = procurement
    root, order = await paid_stock(c)
    path = f"/v1/procurement/requests/{root}"
    legacy = batch_body(order, ["emp"])
    del legacy["allocation_order_id"]
    before = await facts(c, root)
    response = await post(c, f"{path}/{action}", {**legacy, "allocation_review": review}, who="hr")
    assert response.status_code == 422, response.text
    assert await facts(c, root) == before
    first = await post(c, path + "/revise", legacy, who="hr", key="legacy-replay")
    assert first.is_success, first.text
    replay = await post(c, path + "/revise", legacy, who="hr", key="legacy-replay")
    assert replay.is_success and replay.json()["id"] == first.json()["id"]


@pytest.mark.parametrize("action", ["allocation-preview", "revise", "replay"])
async def test_allocation_rejects_correction_header(procurement, action):
    c = procurement
    root, order = await paid_stock(c)
    path = f"/v1/procurement/requests/{root}"
    body = batch_body(order, ["emp"])
    key = "standalone-allocation"
    if action == "replay":
        action = "revise"
        assert (await post(c, f"{path}/{action}", body, who="hr", key=key)).is_success
    before = await facts(c, root)
    for correction in (str(uuid4()), ""):
        response = await c["client"].post(
            f"{path}/{action}",
            json=body,
            headers={**auth("hr"), "Idempotency-Key": key, "Correction-Id": correction},
        )
        assert (response.status_code, response.json().get("detail")) == (
            409,
            "procurement_allocation_standalone_required",
        )
        assert await facts(c, root) == before


async def test_supplier_tenant_checked_on_both_allocation_entries(procurement):
    c = procurement
    root, order = await paid_stock(c)
    settings = c["holder"][0]
    credentials = [
        i.model_copy(update={"tenant": "different"}) if i.user_id == "service" else i
        for i in settings.auth_credentials
    ]
    c["holder"][0] = c["api"].state.settings = settings.model_copy(
        update={"auth_credentials": credentials}
    )
    for action in ("allocation-preview", "revise"):
        r = await post(
            c, f"/v1/procurement/requests/{root}/{action}", batch_body(order, ["emp"]), who="hr"
        )
        assert (r.status_code, r.json().get("detail")) == (
            403,
            "procurement_supplier_tenant_mismatch",
        )


@pytest.mark.parametrize("phase", ["validate", "execute"])
async def test_legacy_revision_fences_committed_bind_with_failed_journal(procurement, phase):
    c = procurement
    root, order = await paid_stock(c, assigned=["emp"])
    body = batch_body(order, ["peer"])
    del body["allocation_order_id"]
    if phase == "execute":
        child = await create_batch(c, root, body)
        assert (await decide(c, child["id"], child["plan_hash"], "procurement", "lead")).is_success
    journal = (await detail(c, root, "hr"))["execution"]
    bind = next(e for e in journal["steps"] if e["operation"] == "money.bind_seat")
    bind.update(status="failed", outcome_unknown=False)
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE execution_runs SET journal=%s WHERE request_id=%s", (Jsonb(journal), root)
        )
    before = await facts(c, root)
    reason = "procurement_existing_effects_require_original_reconciliation"
    if phase == "validate":
        await rejected_batch(c, root, batch_body(order, ["peer"]), 409, reason)
        r = await post(c, f"/v1/procurement/requests/{root}/revise", body, who="hr")
        assert (r.status_code, r.json().get("detail")) == (409, reason)
        assert await facts(c, root) == before
    else:
        assert await drive(c, child["id"]) == "blocked"
        stopped = await detail(c, child["id"], "hr")
        assert stopped["waiting_reason"] == reason
        after = await facts(c, root)
        assert (before["receipts"], before["supplier"]) == (after["receipts"], after["supplier"])


def batch_body(order, people, **changes):
    return {
        "text": "分配已付席位",
        "purpose": "研发",
        "expected_total_cents": 0,
        "allocation_order_id": order,
        "lines": [
            {
                "item_id": "ci-seat",
                "reuse_order_id": order,
                "quantity": max(1, len(people)),
                "assignee_ids": people,
            }
        ],
        **changes,
    }


async def paid_stock(c, *, quantity=3, assigned=None):
    response = await submit(
        c, [("ci-seat", quantity)], who="hr", expected=quantity * 5500, assignee_ids=assigned
    )
    assert response.is_success, response.text
    row = response.json()
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).is_success
    assert await drive(c, row["id"]) == "blocked"
    root = await detail(c, row["id"], "hr")
    [order] = root["procurement_result"]["orders"]
    return root["id"], order


async def rejected_batch(c, root, body, status, reason):
    before = await facts(c, root)
    for action in ("allocation-preview", "revise"):
        response = await post(c, f"/v1/procurement/requests/{root}/{action}", body, who="hr")
        assert (response.status_code, response.json().get("detail")) == (status, reason)
        assert await facts(c, root) == before


@pytest.mark.parametrize("source", ["receipt", "live-order"])
async def test_order_currency_is_proven_and_current(procurement, source):
    c = procurement
    root, order = await paid_stock(c)
    body = batch_body(order, ["emp"])
    path = f"/v1/procurement/requests/{root}"
    reviewed = await post(c, path + "/allocation-preview", body, who="hr")
    assert reviewed.is_success, reviewed.text
    body["allocation_review"] = reviewed.json()["allocation_review"]
    async with c["service"].connection() as conn:
        if source == "receipt":
            reason = "procurement_order_receipt_unproven"
            changed = await conn.execute(
                "UPDATE mockcorp_receipts SET response=jsonb_set(response,'{result,currency}',%s) "
                "WHERE tenant=%s AND response->>'operation'='money.create_order' "
                "AND response->'result'->>'id'=%s AND response->'result'->>'currency'='CNY'",
                (Jsonb("USD"), c["tenant"], order),
            )
        else:
            reason = "procurement_retained_effect_changed"
            changed = await conn.execute(
                "UPDATE mockcorp_state SET state=jsonb_set(state,ARRAY['orders',%s,'currency'],%s) "
                "WHERE tenant=%s AND state->'orders'->%s->>'currency'='CNY'",
                (order, Jsonb("USD"), c["tenant"], order),
            )
        assert changed.rowcount == 1
    view = await detail(c, root, "hr")
    before = await facts(c, root)
    results = [
        await post(c, f"{path}/{action}", body, who="hr")
        for action in ("allocation-preview", "revise")
    ]
    assert [r.status_code for r in results] == [409, 409]
    assert all(r.json()["detail"] == reason for r in results)
    assert view["allocation_scope"] == {"available": False, "reason": reason}
    assert await facts(c, root) == before


async def change_peer_links(c, *, replace):
    # Both fixture accounts are confirmed, unprotected, active and in the same department.
    async with c["service"].connection() as conn, conn.transaction():
        if replace:
            old = await conn.execute(
                "DELETE FROM asset_account_links WHERE tenant=%s AND system='money' "
                "AND person_id='peer' AND status='confirmed'",
                (c["tenant"],),
            )
            assert old.rowcount == 1
        new = await conn.execute(
            "UPDATE asset_account_links SET person_id='peer',version=version+1 "
            "WHERE tenant=%s AND system='money' AND person_id='lead' AND status='confirmed'",
            (c["tenant"],),
        )
        assert new.rowcount == 1


@pytest.mark.parametrize("first_seat", ["original", "batch"])
async def test_person_cannot_receive_another_seat_by_changing_accounts(procurement, first_seat):
    c = procurement
    root, order = await paid_stock(c, assigned=["peer"] if first_seat == "original" else None)
    body = batch_body(order, ["peer"])
    if first_seat == "batch":
        await deliver_batch(c, root, body)
    prior = (await detail(c, root, "hr"))["procurement_result"]
    assert [d["person_id"] for d in prior["deliveries"]] == ["peer"]
    await change_peer_links(c, replace=True)
    await rejected_batch(c, root, body, 409, "procurement_assignee_already_licensed")
    result = (await detail(c, root, "hr"))["procurement_result"]
    assert result["deliveries"] == prior["deliveries"]
    assert (result["delivered_seats"], result["expected_seats"]) == (1, 3)


async def test_worker_rechecks_all_eligible_links_before_binding(procurement):
    c = procurement
    root, order = await paid_stock(c, assigned=["emp"])
    batch = await create_batch(c, root, batch_body(order, ["peer"]))
    approved = await decide(c, batch["id"], batch["plan_hash"], "procurement", "lead")
    assert approved.is_success, approved.text
    await change_peer_links(c, replace=False)
    before = await facts(c, root)
    status = await drive(c, batch["id"])
    view = (await detail(c, root, "hr"))["procurement_result"]
    assert (view["delivered_seats"], view["expected_seats"], status) == (1, 3, "blocked")
    assert (await detail(c, batch["id"], "hr"))["waiting_reason"] == (
        "procurement_assignee_authority_changed"
    )
    after = await facts(c, root)
    for field in ("receipts", "supplier", "ledger"):
        assert after[field] == before[field]


@pytest.mark.parametrize("mapping", ["duplicate-person", "unmapped-account"])
async def test_projection_refuses_conflicting_historical_assignment(
    procurement, monkeypatch, mapping
):
    from core.procurement import paid_allocation

    c = procurement
    root, order = await paid_stock(c, assigned=["emp"])
    await deliver_batch(c, root, batch_body(order, ["peer"]))
    verified_batches = paid_allocation.batches

    async def historical_mapping(*args, **kwargs):
        async for child, proof, reason in verified_batches(*args, **kwargs):
            people = child["snapshot"]["procurement"]["assignments"]["ci-seat"]
            if mapping == "duplicate-person":
                people[0]["person_id"] = "emp"
            else:
                people.clear()
            yield child, proof, reason

    monkeypatch.setattr(paid_allocation, "batches", historical_mapping)
    view = await detail(c, root, "hr")
    reason = "procurement_existing_effects_require_original_reconciliation"
    assert view["allocation_scope"] == {"available": False, "reason": reason}
    assert view["procurement_result"]["delivered_seats"] == 1
    await rejected_batch(c, root, batch_body(order, ["hr"]), 409, reason)


async def test_same_item_mixed_sources_are_not_a_unique_original_order(procurement):
    c = procurement
    _, stock = await paid_stock(c)
    q = (await quote(c, "ci-seat", 2, "hr")).json()
    row = await post(
        c,
        "/v1/procurement/requests",
        {
            "text": "采购",
            "purpose": "研发",
            "expected_total_cents": 11000,
            "exception_reason": "不同项目另需库存",
            "lines": [
                {
                    "item_id": "ci-seat",
                    "quantity": 3,
                    "assignee_ids": ["emp"],
                    "reuse_allocations": [{"order_id": stock, "assignee_ids": ["emp"]}],
                    "quote": q["quote"],
                }
            ],
        },
        who="hr",
    )
    assert row.is_success, row.text
    root = row.json()["id"]
    assert (await decide(c, root, row.json()["plan_hash"], "procurement", "lead")).is_success
    await drive(c, root)
    original = await detail(c, root, "hr")
    [bought] = original["procurement_result"]["orders"]
    assert bought != stock
    reason = "procurement_allocation_unique_order_required"
    assert original["allocation_scope"] == {"available": False, "reason": reason}
    for order in (stock, bought):
        await rejected_batch(c, root, batch_body(order, ["peer"]), 409, reason)


async def test_recovery_waits_for_proof_of_non_commit(procurement):
    c = procurement
    key = str(uuid4())
    op_id = operation_id(c["subjects"]["hr"], key)
    path = f"/v1/procurement/attempts/{key}"
    async with c["service"].connection() as writer, writer.transaction():
        await writer.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended('procurement-operation:' || %s, 0))",
            (op_id,),
        )
        async with asyncio.timeout(5):
            pending = await c["client"].get(path, headers=auth("hr"))
        assert (pending.status_code, pending.json().get("detail")) == (
            409,
            "procurement_attempt_in_progress",
        )
    missing = await c["client"].get(path, headers=auth("hr"))
    assert (missing.status_code, missing.json().get("detail")) == (
        404,
        "procurement_attempt_not_committed",
    )


async def test_recovery_during_parent_row_lock_preserves_attempt_and_recovers_unique_batch(
    procurement,
):
    c = procurement
    root, order = await paid_stock(c)
    key = str(uuid4())
    lookup = f"/v1/procurement/attempts/{key}"
    service = c["service"]
    async with (
        service.connection() as blocker,
        service.connection() as observer,
        asyncio.TaskGroup() as tasks,
        blocker.transaction(),
    ):
        await blocker.execute("SELECT 1 FROM approval_requests WHERE id=%s FOR UPDATE", (root,))
        path = f"/v1/procurement/requests/{root}/revise"
        writer = tasks.create_task(post(c, path, batch_body(order, ["emp"]), who="hr", key=key))
        async with asyncio.timeout(10):
            while True:
                waiting = await observer.execute(
                    "SELECT 1 FROM pg_stat_activity WHERE datname=current_database() "
                    "AND wait_event_type='Lock' AND %s=ANY(pg_blocking_pids(pid)) "
                    "AND query LIKE 'SELECT * FROM approval_requests%%FOR UPDATE'",
                    (blocker.info.backend_pid,),
                )
                if await waiting.fetchone():
                    break
                await asyncio.sleep(0.02)
            pending = await c["client"].get(lookup, headers=auth("hr"))
    committed = writer.result()
    assert committed.status_code == 200, committed.text
    recovered = await c["client"].get(lookup, headers=auth("hr"))
    assert recovered.status_code == 200, recovered.text
    [op] = (await facts(c, root))["operations"]
    assert op["result_request_id"] == recovered.json()["id"] == committed.json()["id"]
    assert (pending.status_code, pending.json().get("detail")) == (
        409,
        "procurement_attempt_in_progress",
    )


async def test_post_commit_drive_409_preserves_committed_batch_for_recovery(
    procurement,
    monkeypatch,
):
    c = procurement
    root, order = await paid_stock(c)
    key = str(uuid4())
    path = f"/v1/procurement/requests/{root}/revise"
    lookup = f"/v1/procurement/attempts/{key}"
    before = await facts(c, root)
    invalid = await post(c, path, batch_body(order, ["emp", "emp"]), who="hr", key=key)
    assert invalid.status_code == 422, invalid.text
    assert await facts(c, root) == before
    missing = await c["client"].get(lookup, headers=auth("hr"))
    assert (missing.status_code, missing.json().get("detail")) == (
        404,
        "procurement_attempt_not_committed",
    )

    async def unavailable(*args):
        raise ApprovalError(409, "stage_checkpoint_inconsistent")

    monkeypatch.setattr(c["service"], "drive", unavailable)
    result = await post(c, path, batch_body(order, ["emp"]), who="hr", key=key)
    recovered = await c["client"].get(lookup, headers=auth("hr"))
    assert recovered.status_code == 200, recovered.text
    [op] = (await facts(c, root))["operations"]
    expected_id = operation_id(c["subjects"]["hr"], key)
    assert op["result_request_id"] == recovered.json()["id"] == expected_id
    assert (result.status_code, result.json().get("detail")) == (
        503,
        "procurement_operation_committed_result_unavailable",
    )


async def test_recovery_during_initial_submission_returns_committed_request(
    procurement,
    monkeypatch,
):
    c = procurement
    key = str(uuid4())
    path = f"/v1/procurement/attempts/{key}"
    saved, release = asyncio.Event(), asyncio.Event()
    persist = c["service"].persist_prepared

    async def pause_before_commit(*args, **kwargs):
        row = await persist(*args, **kwargs)
        saved.set()
        await release.wait()
        return row

    monkeypatch.setattr(c["service"], "persist_prepared", pause_before_commit)
    writer = asyncio.create_task(
        submit(c, [("ci-seat", 1)], who="hr", expected=5500, key_value=key)
    )
    try:
        async with asyncio.timeout(10):
            await saved.wait()
            pending = await c["client"].get(path, headers=auth("hr"))
    finally:
        release.set()
        committed = await writer
    assert (pending.status_code, pending.json().get("detail")) == (
        409,
        "procurement_attempt_in_progress",
    )
    assert committed.is_success, committed.text
    recovered = await c["client"].get(path, headers=auth("hr"))
    assert recovered.is_success and recovered.json()["id"] == committed.json()["id"]


async def test_preview_is_read_only_and_confirmation_replays_on_original_id(procurement):
    c = procurement
    root, order = await paid_stock(c)
    path = f"/v1/procurement/requests/{root}"
    body = batch_body(order, ["emp"])
    before = await facts(c, root)
    preview = await c["client"].post(path + "/allocation-preview", json=body, headers=auth("hr"))
    assert preview.status_code == 200, preview.text
    review = preview.json()
    assert (review["paid_cents"], review["remaining_payable_cents"]) == (16500, 0)
    assert review["reused_licenses"][0]["assignee_ids"] == ["emp"]
    assert review["reused_licenses"][0]["order_id"] == order
    assert await facts(c, root) == before
    key = "first-paid-batch"
    first = await post(c, path + "/revise", body, who="hr", key=key)
    assert first.status_code == 200, first.text
    after = await facts(c, root)
    replay = await post(c, path + "/revise", body, who="hr", key=key)
    assert replay.is_success and replay.json()["id"] == first.json()["id"]
    changed = await post(c, path + "/revise", batch_body(order, ["peer"]), who="hr", key=key)
    assert (changed.status_code, changed.json()["detail"]) == (
        409,
        "procurement_operation_key_conflict",
    )
    assert await facts(c, root) == after


async def test_assignees_and_remaining_capacity_are_checked_before_any_write(procurement):
    c = procurement
    root, order = await paid_stock(c, assigned=["emp"])
    for people, status, reason in [
        (["back_emp"], 403, "procurement_assignee_forbidden"),
        (["security"], 409, "procurement_assignee_mapping_required"),
        (["peer", "peer"], 422, "procurement_assignee_quantity_invalid"),
        (["emp", "peer"], 409, "procurement_assignee_already_licensed"),
        ([], 422, "procurement_assignee_quantity_invalid"),
        (["peer", "lead", "hr"], 409, "procurement_reuse_license_capacity_changed"),
    ]:
        await rejected_batch(c, root, batch_body(order, people), status, reason)


async def test_competing_batches_and_stale_page_keep_one_original_order(procurement):
    c = procurement
    root, order = await paid_stock(c, assigned=["emp"])
    path = f"/v1/procurement/requests/{root}"
    before = await facts(c, root)
    body = batch_body(order, ["peer"])
    for _ in range(2):
        assert (await post(c, path + "/allocation-preview", body, who="hr")).is_success
    assert await facts(c, root) == before
    responses = await asyncio.gather(*(post(c, path + "/revise", body, who="hr") for _ in range(2)))
    assert sorted(r.status_code for r in responses) == [200, 409]
    batch = next(r.json() for r in responses if r.is_success)
    assert len((await facts(c, root))["requests"]) == len(before["requests"]) + 1
    await rejected_batch(c, root, body, 409, "procurement_allocation_batch_in_progress")
    waiting = await detail(c, root, "hr")
    assert waiting["allocation_scope"] == {
        "available": False,
        "reason": "procurement_allocation_batch_in_progress",
    }
    assert waiting["procurement_result"]["delivered_seats"] == 1
    assert (await decide(c, batch["id"], batch["plan_hash"], "procurement", "lead")).is_success
    assert await drive(c, batch["id"]) == "succeeded"
    after = await facts(c, root)
    assert after["ledger"] == before["ledger"]
    assert after["supplier"]["orders"] == before["supplier"]["orders"]
    assert after["supplier"]["balance_cents"] == before["supplier"]["balance_cents"]
    [receipt] = [r for r in after["receipts"] if r not in before["receipts"]]
    final = (await detail(c, root, "hr"))["procurement_result"]
    assert (final["delivered_seats"], final["expected_seats"], final["pending_seats"]) == (2, 3, 1)
    assert ("peer", receipt["key"]) in {
        (d["person_id"], d["receipt_key"]) for d in final["deliveries"]
    }
    await rejected_batch(c, root, body, 409, "procurement_assignee_already_licensed")
    await rejected_batch(
        c,
        root,
        batch_body(order, ["lead", "hr"]),
        409,
        "procurement_reuse_license_capacity_changed",
    )
    legacy = {k: v for k, v in body.items() if k != "allocation_order_id"}
    refused = await post(c, path + "/revise", legacy, who="hr")
    assert (refused.status_code, refused.json()["detail"]) == (
        409,
        "procurement_revision_already_replaced",
    )
    assert await facts(c, root) == after


async def test_stopped_batches_release_seats_without_becoming_deliveries(procurement):
    c = procurement
    root, order = await paid_stock(c)
    path = f"/v1/procurement/requests/{root}/revise"
    before = await facts(c, root)
    for stop in ("reject", "cancel", "deliver", "deliver"):
        person = (
            "peer"
            if stop == "deliver"
            and (await detail(c, root, "hr"))["procurement_result"]["delivered_seats"]
            else "emp"
        )
        response = await post(c, path, batch_body(order, [person]), who="hr")
        assert response.is_success, response.text
        batch = response.json()
        if stop == "deliver":
            assert (
                await decide(c, batch["id"], batch["plan_hash"], "procurement", "lead")
            ).is_success
            assert await drive(c, batch["id"]) == "succeeded"
        else:
            reject = stop == "reject"
            action = "decision" if reject else "cancellation"
            result = await post(
                c,
                f"/v1/approval-requests/{batch['id']}/{action}",
                {
                    "plan_hash": batch["plan_hash"],
                    "operation_id": str(uuid4()),
                    "reason": "重新核对",
                    **({"gate_id": "procurement", "decision": "reject"} if reject else {}),
                },
                who="lead" if reject else "hr",
            )
            assert result.is_success, result.text
            view = (await detail(c, root, "hr"))["procurement_result"]
            assert view["pending_seats"] == 3 and not view["deliveries"] and not view["seat_ids"]
    view = (await detail(c, root, "hr"))["procurement_result"]
    assert (view["delivered_seats"], view["pending_seats"]) == (2, 1)
    assert {d["person_id"] for d in view["deliveries"]} == {"emp", "peer"}
    after = await facts(c, root)
    assert (
        after["ledger"] == before["ledger"]
        and len(after["receipts"]) == len(before["receipts"]) + 2
    )


@pytest.mark.parametrize("source", ["original", "batch"])
@pytest.mark.parametrize(
    "fault,reason",
    [
        ("missing", "procurement_order_receipt_unproven"),
        ("keyless", "procurement_order_receipt_unproven"),
        ("wrong_order", "procurement_order_receipt_unproven"),
        ("receipt_without_success", "procurement_existing_effects_require_original_reconciliation"),
        ("unknown", "procurement_existing_effects_require_original_reconciliation"),
    ],
)
async def test_uncertain_binding_is_read_only_on_original(procurement, source, fault, reason):
    c = procurement
    root, order = await paid_stock(c, assigned=["emp"])
    target = root
    if source == "batch":
        response = await post(
            c, f"/v1/procurement/requests/{root}/revise", batch_body(order, ["peer"]), who="hr"
        )
        assert response.is_success, response.text
        batch = response.json()
        target = batch["id"]
        assert (await decide(c, target, batch["plan_hash"], "procurement", "lead")).is_success
        assert await drive(c, target) == "succeeded"
    journal = (await detail(c, target, "hr"))["execution"]
    [entry] = [e for e in journal["steps"] if e["operation"] == "money.bind_seat"]
    key = entry["key"]
    # Isolated supplier/journal fault after normal approval and worker execution.
    async with c["service"].connection() as conn:
        if fault == "missing":
            await conn.execute(
                "DELETE FROM mockcorp_receipts WHERE tenant=%s AND key=%s", (c["tenant"], key)
            )
        elif fault == "wrong_order":
            await conn.execute(
                "UPDATE mockcorp_receipts SET response=jsonb_set(response,"
                "'{result,order_id}',%s) WHERE tenant=%s AND key=%s",
                (Jsonb("different-order"), c["tenant"], key),
            )
        else:
            if fault == "keyless":
                assert entry["status"] == "succeeded"
                del entry["key"]
            else:
                entry.update(status="failed", outcome_unknown=fault == "unknown")
            await conn.execute(
                "UPDATE execution_runs SET journal=%s WHERE request_id=%s", (Jsonb(journal), target)
            )
    before = await facts(c, root)
    for _ in range(2):
        view = await detail(c, root, "hr")
        assert view["allocation_scope"] == {"available": False, "reason": reason}
        result = view["procurement_result"]
        assert result["status"] == "needs_reconciliation"
        assert result["delivered_seats"] == (1 if source == "batch" else 0)
        assert entry["result"]["id"] not in result["seat_ids"]
        assert entry["result"]["id"] not in {d["seat_id"] for d in result["deliveries"]}
        assert key not in {d["receipt_key"] for d in result["deliveries"]}
        assert await facts(c, root) == before
    if source == "batch":
        child = await detail(c, target, "hr")
        assert child["revision_scope"] == {"available": False, "reason": reason}
        projected = child["procurement_result"]
        assert projected["status"] == result["status"]
        assert projected["delivered_seats"] == result["delivered_seats"]
        assert projected["seat_ids"] == projected["deliveries"] == []
    await rejected_batch(c, root, batch_body(order, ["lead"]), 409, reason)


@pytest.mark.parametrize("where", ["original", "batch"])
async def test_unproven_receipt_keeps_independent_siblings(procurement, where):
    c = procurement
    root, order = await paid_stock(
        c, quantity=4, assigned=["emp", "peer"] if where == "original" else []
    )
    first_batch = None
    if where == "batch":
        first_batch = await deliver_batch(c, root, batch_body(order, ["emp", "peer"]))
    last_batch = await deliver_batch(c, root, batch_body(order, ["lead"]))
    delivered = (await detail(c, root, "hr"))["procurement_result"]["deliveries"]
    bad = next(d for d in delivered if d["person_id"] == "emp")
    async with c["service"].connection() as conn:
        await conn.execute(
            "DELETE FROM mockcorp_receipts WHERE tenant=%s AND key=%s",
            (c["tenant"], bad["receipt_key"]),
        )
    view = await detail(c, root, "hr")
    result = view["procurement_result"]
    assert view["allocation_scope"] == {
        "available": False,
        "reason": "procurement_order_receipt_unproven",
    }
    assert result["status"] == "needs_reconciliation"
    assert result["delivered_seats"] == 2 and "pending_seats" not in result
    assert result["deliveries"] == [d for d in delivered if d != bad]
    assert set(result["seat_ids"]) == {d["seat_id"] for d in delivered if d != bad}
    if first_batch:
        child = (await detail(c, first_batch, "hr"))["procurement_result"]
        assert child["status"] == "needs_reconciliation" and child["delivered_seats"] == 1
        [peer] = child["deliveries"]
        assert peer["person_id"] == "peer" and child["seat_ids"] == [peer["seat_id"]]
    last = (await detail(c, last_batch, "hr"))["procurement_result"]
    assert last["status"] == result["status"] and last["delivered_seats"] == 2
    assert {s["seat_id"] for s in last["retained_seats"]} | set(last["seat_ids"]) == set(
        result["seat_ids"]
    )
    await rejected_batch(
        c, root, batch_body(order, ["hr"]), 409, "procurement_order_receipt_unproven"
    )


@pytest.mark.parametrize(
    "status,reason",
    [
        (403, "approval_read_forbidden"),
        (403, "approval_policy_denied"),
        (404, "approval_not_found"),
    ],
)
async def test_unreadable_batch_reports_permission_reason(procurement, monkeypatch, status, reason):
    from core.errors import ApprovalError

    c = procurement
    root, order = await paid_stock(c)
    batch = await create_batch(c, root, batch_body(order, ["peer"]))
    readable = c["service"].readable

    async def restricted(row, subject, **kwargs):
        if row["id"] == batch["id"] and subject.id == "hr":
            raise ApprovalError(status, reason)
        return await readable(row, subject, **kwargs)

    monkeypatch.setattr(c["service"], "readable", restricted)
    view = await detail(c, root, "hr")
    assert view["allocation_scope"] == {
        "available": False,
        "reason": reason,
        **({"forbidden": True} if status == 403 else {}),
    }
    await rejected_batch(c, root, batch_body(order, ["emp"]), status, reason)


async def test_refund_in_purchase_receipt_is_not_proof_of_paid_stock(procurement):
    c = procurement
    root, order = await paid_stock(c)
    view = await detail(c, root, "hr")
    assert view["allocation_scope"]["available"]
    [purchase] = view["revision_scope"]["orders"]
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE mockcorp_receipts SET response=jsonb_set(response,'{result,refunded_cents}',"
            "'1'::jsonb) WHERE tenant=%s AND key=%s",
            (c["tenant"], purchase["receipt_key"]),
        )
    assert c["store"].snapshot(c["tenant"])["orders"][order]["refunded_cents"] == 0
    reason = "procurement_order_receipt_unproven"
    await rejected_batch(c, root, batch_body(order, ["emp"]), 409, reason)
    scope = (await detail(c, root, "hr"))["allocation_scope"]
    assert scope == {"available": False, "reason": reason}


@pytest.mark.parametrize(
    "change", ["expired", "department", "cost_department_id", "currency", "subscription_status"]
)
async def test_license_drift_after_review_closes_original_allocation(procurement, change):
    c = procurement
    root, order = await paid_stock(c, assigned=["emp"])
    body = batch_body(order, ["peer"])
    review = await post(c, f"/v1/procurement/requests/{root}/allocation-preview", body, who="hr")
    assert review.is_success, review.text
    body["allocation_review"] = review.json()["allocation_review"]
    async with c["service"].connection() as conn:
        if change == "expired":
            await conn.execute(
                "UPDATE mockcorp_state SET state=jsonb_set(state,"
                "ARRAY['orders',%s,'purchased_at'],%s) WHERE tenant=%s",
                (order, Jsonb("2000-01-01T00:00:00+00:00"), c["tenant"]),
            )
        elif change == "department":
            await conn.execute(
                "UPDATE mockcorp_asset_metadata SET department_id='other' WHERE tenant=%s "
                "AND system='money' AND resource_id=%s",
                (c["tenant"], order),
            )
        else:
            invalid = {
                "cost_department_id": "other",
                "currency": "USD",
                "subscription_status": "inactive",
            }
            await conn.execute(
                "UPDATE mockcorp_asset_metadata SET data=jsonb_set(data,ARRAY[%s]::text[],%s) "
                "WHERE tenant=%s AND system='money' AND resource_id=%s",
                (change, Jsonb(invalid[change]), c["tenant"], order),
            )
    reason = "procurement_reuse_license_unqualified"
    before = await facts(c, root)
    view = await detail(c, root, "hr")
    assert view["allocation_scope"] == {"available": False, "reason": reason}
    assert view["procurement_result"]["delivered_seats"] == 1
    assert await facts(c, root) == before
    await rejected_batch(c, root, body, 409, reason)


async def test_external_bindings_exhaust_the_actual_order_capacity(procurement):
    c = procurement
    root, order = await paid_stock(c, quantity=2)
    other = batch_body(order, ["emp", "peer"])
    del other["allocation_order_id"]
    r = await post(c, "/v1/procurement/requests", other, who="hr")
    assert r.is_success, r.text
    child = r.json()
    assert (await decide(c, child["id"], child["plan_hash"], "procurement", "lead")).is_success
    assert await drive(c, child["id"]) == "succeeded"
    view = await detail(c, root, "hr")
    assert view["procurement_result"]["delivered_seats"] == 0
    reason = "procurement_reuse_license_capacity_changed"
    assert view["allocation_scope"] == {"available": False, "reason": reason}
    await rejected_batch(c, root, batch_body(order, ["lead"]), 409, reason)


async def test_long_cancelled_chain_can_still_deliver_on_original(procurement):
    c = procurement
    root, order = await paid_stock(c)
    body = batch_body(order, ["peer"])
    for _ in range(11):
        child = await create_batch(c, root, body)
        r = await post(
            c,
            f"/v1/approval-requests/{child['id']}/cancellation",
            {
                "plan_hash": child["plan_hash"],
                "operation_id": str(uuid4()),
                "reason": "再核对",
            },
            who="hr",
        )
        assert r.is_success, r.text
    await deliver_batch(c, root, body)
    view = await detail(c, root, "hr")
    assert (
        view["allocation_scope"]["available"] and view["procurement_result"]["pending_seats"] == 2
    )


@pytest.mark.parametrize("changed", ["policy", "mapping", "purpose", "valid_until"])
async def test_review_binding_rechecked_under_original_lock(procurement, changed):
    c = procurement
    root, order = await paid_stock(c)
    path = f"/v1/procurement/requests/{root}"
    body = batch_body(order, ["emp"])
    reviewed = await post(c, path + "/allocation-preview", body, who="hr")
    assert reviewed.is_success, reviewed.text
    if changed == "policy":
        assert (
            await post(
                c,
                "/v1/procurement/threshold",
                {"threshold_cents": 10000, "reason": "季度调整"},
                who="finance",
            )
        ).is_success
    elif changed == "valid_until":
        [license] = reviewed.json()["reused_licenses"]
        valid_until = datetime.fromisoformat(license["valid_until"]) - timedelta(days=1)
        assert valid_until > datetime.now(UTC)
        async with c["service"].connection() as conn:
            await conn.execute(
                "UPDATE mockcorp_state SET state=jsonb_set(state,"
                "ARRAY['orders',%s,'purchased_at'],%s) WHERE tenant=%s",
                (order, Jsonb((valid_until - timedelta(days=365)).isoformat()), c["tenant"]),
            )
    elif changed == "purpose":
        body["purpose"] = "另一项用途"
    else:
        headers = {**auth("hr"), "Include-Mapping-Version": "true"}
        directory = await c["client"].get("/v1/procurement/people", headers=headers)
        people = {p["id"]: p for p in directory.json()["items"]}
        async with c["service"].connection() as conn:
            await conn.execute(
                "UPDATE asset_account_links SET version=version+1 WHERE tenant=%s "
                "AND system='money' AND person_id='emp'",
                (c["tenant"],),
            )
        refreshed = await c["client"].get("/v1/procurement/people", headers=headers)
        current = {p["id"]: p for p in refreshed.json()["items"]}
        assert people["emp"].get("mapping_version") != current["emp"].get("mapping_version")
        assert people["peer"] == current["peer"]
    before = await facts(c, root)
    token = reviewed.json().get("allocation_review")
    r = await post(
        c, path + "/revise", {**body, **({"allocation_review": token} if token else {})}, who="hr"
    )
    assert (r.status_code, r.json().get("detail")) == (409, "procurement_allocation_review_changed")
    assert await facts(c, root) == before
    updated = (await post(c, path + "/allocation-preview", body, who="hr")).json()
    assert token and token != updated["allocation_review"]
    if changed == "valid_until":
        assert updated["reused_licenses"][0]["valid_until"] == valid_until.isoformat()
    assert updated["high_amount"] == (changed == "policy")
    await create_batch(c, root, {**body, "allocation_review": updated["allocation_review"]})


async def test_zero_payable_batch_keeps_original_high_amount_gates_and_replay(procurement):
    c = procurement
    amount = 3 * 259900
    purchase = await submit(
        c, [("design-seat", 3)], who="hr", expected=amount, assignee_ids=["emp"]
    )
    assert purchase.is_success, purchase.text
    original = purchase.json()
    root = original["id"]
    gates = [g["gate_id"] for g in original["gates"]]
    assert gates == ["procurement", "finance"]
    for gate, actor in zip(gates, ("lead", "finance"), strict=True):
        assert (await decide(c, root, original["plan_hash"], gate, actor)).is_success
        await drive(c, root)
    view = await detail(c, root, "hr")
    [order] = view["procurement_result"]["orders"]
    assert view["procurement_result"]["delivered_seats"] == 1
    # A looser rule for new purchases must not downgrade this already-approved original.
    change = await post(
        c,
        "/v1/procurement/threshold",
        {
            "threshold_cents": 800000,
            "reason": "季度预算调整",
        },
        who="finance",
    )
    assert change.is_success, change.text
    path = f"/v1/procurement/requests/{root}"
    body = batch_body(order, ["peer"])
    body["lines"][0]["item_id"] = "design-seat"
    before = await facts(c, root)
    preview = await post(c, path + "/allocation-preview", body, who="hr")
    assert preview.is_success, preview.text
    review = preview.json()
    assert (review["approval_total_cents"], review["remaining_payable_cents"]) == (amount, 0)
    assert await facts(c, root) == before
    # Version alone can drift even though both the live cents and the frozen gate stay put.
    republished = await post(
        c,
        "/v1/procurement/threshold",
        {"threshold_cents": 800000, "reason": "新版本维持现行额度"},
        who="finance",
    )
    assert republished.is_success, republished.text
    assert republished.json()["policy_version"] != change.json()["policy_version"]
    before = await facts(c, root)
    stale = await post(
        c, path + "/revise", {**body, "allocation_review": review["allocation_review"]}, who="hr"
    )
    assert (stale.status_code, stale.json().get("detail")) == (
        409,
        "procurement_allocation_review_changed",
    )
    assert await facts(c, root) == before
    refreshed = await post(c, path + "/allocation-preview", body, who="hr")
    assert refreshed.is_success, refreshed.text
    assert refreshed.json()["allocation_review"] != review["allocation_review"]
    body["allocation_review"] = refreshed.json()["allocation_review"]
    key = "reviewed-high-value-batch"
    first = await post(c, path + "/revise", body, who="hr", key=key)
    assert first.is_success, first.text
    batch = first.json()
    assert [g["gate_id"] for g in batch["gates"]] == gates
    assert review["high_amount"] and batch["snapshot"]["procurement"]["high_amount"]
    assert all(g["contract"]["candidate_scope"]["amount_cents"] == amount for g in batch["gates"])
    assert batch["gates"][0]["contract"]["confirmation_only"]
    assert (await decide(c, batch["id"], batch["plan_hash"], "procurement", "lead")).is_success
    await drive(c, batch["id"])
    assert (await detail(c, batch["id"], "finance"))["current_gate"] == "finance"
    assert (await facts(c, root))["receipts"] == before["receipts"]
    limited = await decide(c, batch["id"], batch["plan_hash"], "finance", "limited")
    assert (limited.status_code, limited.json().get("detail")) == (403, "approval_limit_exceeded")
    for inputs in [
        review,
        batch["snapshot"]["procurement"],
        batch["gates"][-1]["contract"]["candidate_scope"],
    ]:
        assert inputs["threshold_cents"] == 500000
        assert inputs["policy_version"] == original["snapshot"]["procurement"]["policy_version"]
    assert (await decide(c, batch["id"], batch["plan_hash"], "finance", "finance")).is_success
    assert await drive(c, batch["id"]) == "succeeded"
    after = await facts(c, root)
    assert (
        after["ledger"] == before["ledger"]
        and after["supplier"]["orders"] == before["supplier"]["orders"]
    )
    [receipt] = [r for r in after["receipts"] if r not in before["receipts"]]
    assert receipt["response"]["operation"] == "money.bind_seat"
    assert receipt["response"]["result"]["order_id"] == order
    result = (await detail(c, root, "hr"))["procurement_result"]
    assert (result["delivered_seats"], result["expected_seats"], result["pending_seats"]) == (
        2,
        3,
        1,
    )
    replay = await post(c, path + "/revise", body, who="hr", key=key)
    assert replay.is_success and replay.json()["id"] == batch["id"]
    changed = await post(c, path + "/revise", {**body, "purpose": "changed"}, who="hr", key=key)
    assert (changed.status_code, changed.json()["detail"]) == (
        409,
        "procurement_operation_key_conflict",
    )
    assert await facts(c, root) == after
