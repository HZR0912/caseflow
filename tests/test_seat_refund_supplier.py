"""Supplier-side seat refund accounting against real Postgres and approval gates."""

import asyncio
from threading import Event
from uuid import uuid4

import httpx
import pytest
from apps.mockcorp import asset_operations
from apps.mockcorp import service as supplier_service
from apps.mockcorp.domain import BusinessError
from apps.mockcorp.service import MockCorp
from core.access_lifecycle.undo import preflight
from core.assets.contracts import InventoryRequest
from core.assets.service import InventoryService
from core.assets.workflow import prepare_seat_stop, submit_seat_stop
from core.errors import ApprovalError
from core.graph.approval_service import digest
from core.procurement import operations, seat_refund_reviews
from core.tools.grant import CallAuthorizer
from core.tools.mcp_gateway import McpToolGateway

from tests.test_aftercare_asset_contract import paid_seat
from tests.test_aftercare_rebind_intake import aftercare  # noqa: F401
from tests.test_mcp_asset_versions_integration import external_edit
from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401
from tests.test_p7_completion_integration import post, purchased_unassigned
from tests.test_p7_procurement_integration import decide, drive, ledger
from tests.test_p7_procurement_integration import procurement as procurement
from tests.test_seat_refund_resolution import stopped_case
from tests.test_t15_allocation_unknown_verification_integration import (
    interrupted_worker,
    submit_reuse,
)

pytestmark = pytest.mark.integration


async def seed_case(c, parent, order_id, units, *, on_locked=None):
    """Use the production finance preparer before the assistant submit facade exists."""
    service = c["service"]
    requester = service.current_subject("emp", c["tenant"])
    case_id, request_id = uuid4(), str(uuid4())
    async with service.connection() as conn, conn.transaction():
        await conn.execute(
            "SELECT tenant FROM mockcorp_state WHERE tenant=%s FOR UPDATE", (c["tenant"],)
        )
        if on_locked:
            await on_locked()
        parent = await (
            await conn.execute("SELECT * FROM approval_requests WHERE id=%s", (parent["id"],))
        ).fetchone()
        journal = await operations.journal(conn, parent, service=service)
        payment = next(e for e in journal if e["operation"] == "money.create_order")
        saved = await operations.verified_refundable_order(
            conn, service, c["tenant"], order_id, payment["key"]
        )
        case = dict(
            id=case_id,
            tenant=c["tenant"],
            source_request_id=parent["id"],
            order_id=order_id,
            requester=requester.id,
            business_key=uuid4(),
            input_hash=digest([order_id, units]),
            reason="Unused stock",
            payment_receipt_key=payment["key"],
            source_plan_hash=parent["plan_hash"],
            seat_units=units,
            cap_cents=5500 * units,
        )
        await conn.execute(
            "INSERT INTO procurement_seat_refund_cases (id,tenant,source_request_id,order_id,"
            "requester,business_key,input_hash,reason,payment_receipt_key,source_plan_hash,"
            "seat_units,cap_cents,status) VALUES (%(id)s,%(tenant)s,%(source_request_id)s,"
            "%(order_id)s,%(requester)s,%(business_key)s,%(input_hash)s,%(reason)s,"
            "%(payment_receipt_key)s,%(source_plan_hash)s,%(seat_units)s,%(cap_cents)s,'awaiting_approval')",
            case,
        )
        await conn.execute(
            "INSERT INTO procurement_seat_refund_claims (case_id,tenant,order_id,units) "
            "VALUES (%s,%s,%s,%s)",
            (case_id, c["tenant"], order_id, units),
        )
        claims = await seat_refund_reviews.verify_claims(conn, case, saved, policy="seat_refund_b1")
        body, prepared = await seat_refund_reviews.prepare_case(
            conn, parent, case, saved, claims, amount=case["cap_cents"]
        )
        stored = await service.persist_prepared(
            conn, body, requester, request_id, prepared, request_id, case["input_hash"]
        )
        await operations.link(conn, parent, request_id, "refund", requester)
        await conn.execute(
            "UPDATE procurement_seat_refund_cases SET refund_request_id=%s WHERE id=%s",
            (request_id, case_id),
        )
    return request_id, stored["plan_hash"], prepared.plan.steps[0].arguments, case_id


def bind(money, tenant, order, user, key):
    return money.execute(tenant, "money.bind_seat", {"order_id": order, "user_id": user}, key=key)


@pytest.mark.parametrize("units", [1, 2])
async def test_refund_posts_units_once_and_only_leaves_real_capacity(procurement, units):
    c = procurement
    parent, order = await purchased_unassigned(c)
    request, plan_hash, args, case = await seed_case(c, parent, order, units)
    money = MockCorp(c["store"], c["store"].settings)
    tenant = c["tenant"]
    users = list(c["store"].snapshot(tenant)["users"])
    assert money.execute(tenant, "money.refund", args, key="unsigned").status == 403
    supervisor = await decide(c, request, plan_hash, "procurement", "lead")
    assert supervisor.status_code == 200, supervisor.text
    assert await drive(c, request) == "awaiting_approval"
    assert not c["store"].snapshot(tenant)["refunds"]
    finance = await decide(c, request, plan_hash, "finance", "finance")
    assert finance.status_code == 200, finance.text
    failures, refund_calls, lost_keys = [], [], []

    async def observe_supplier(response):
        if response.is_error:
            await response.aread()
            failures.append((response.request.url.path, response.text))
        if response.request.url.path == "/v1/money/refunds":
            key = response.request.headers["Idempotency-Key"]
            refund_calls.append(key)
            if units == 1 and response.is_success and not lost_keys:
                lost_keys.append(key)
                raise httpx.ReadTimeout(
                    "test: committed refund response lost", request=response.request
                )

    c["provider"].event_hooks["response"].append(observe_supplier)
    result = await drive(c, request)
    async with c["service"].connection() as conn:
        saved = await (
            await conn.execute(
                "SELECT c.status,q.state,r.journal FROM procurement_seat_refund_cases c "
                "JOIN procurement_seat_refund_claims q ON q.case_id=c.id "
                "JOIN execution_runs r ON r.request_id=c.refund_request_id WHERE c.id=%s",
                (case,),
            )
        ).fetchone()
    assert result == "succeeded", (failures, saved["journal"] if saved else None)
    assert (saved["status"], saved["state"]) == ("refunded", "refunded")
    original_key = saved["journal"]["steps"][0]["key"]
    replay = money.execute(tenant, "money.refund", args, key=original_key)
    assert replay.status == 201 and replay.headers["Idempotency-Replayed"] == "true"
    assert money.execute(tenant, "money.refund", args, key=original_key + "new").status == 403
    assert replay.body["result"]["seat_units"] == units
    assert refund_calls == [original_key]
    assert lost_keys == ([original_key] if units == 1 else [])
    remaining = await asyncio.to_thread(bind, money, tenant, order, users[0], "remaining")
    assert remaining.status == (201 if units == 1 else 409), remaining.body
    oversell = await asyncio.to_thread(bind, money, tenant, order, users[1], "oversell")
    assert oversell.status == 409, oversell.body
    state = c["store"].snapshot(tenant)
    assert state["orders"][order]["refunded_seat_count"] == units
    assert len(state["refunds"]) == 1 and len(state["seats"]) == 2 - units
    refunds = [row for row in (await ledger(c))["items"] if row["entry_type"] == "refund"]
    assert [row["amount_cents"] for row in refunds] == [5500 * units]


async def test_restore_cannot_take_seat_reserved_by_unknown_bind(procurement, monkeypatch):
    c = procurement
    store, svc, tenant = c["store"], c["service"], c["tenant"]
    parent, order = await purchased_unassigned(c)
    request, plan_hash, _, _ = await seed_case(c, parent, order, 1)
    assert (await decide(c, request, plan_hash, "procurement", "lead")).is_success
    assert await drive(c, request) == "awaiting_approval"
    assert (await decide(c, request, plan_hash, "finance", "finance")).is_success
    assert await drive(c, request) == "succeeded"

    money = MockCorp(store, store.settings)
    user = next(iter(store.snapshot(tenant)["users"]))
    bound = await asyncio.to_thread(bind, money, tenant, order, user, "old-seat")
    assert bound.status == 201, bound.body
    seat_id = bound.body["result"]["id"]
    active = store.snapshot(tenant)["seats"][seat_id]
    inactive = {**active, "active": False}
    external_edit(c, "seats", seat_id, inactive)
    async with svc.connection() as conn:
        revision = await (
            await conn.execute(
                "SELECT version FROM mockcorp_resource_versions "
                "WHERE tenant=%s AND collection='seats' AND resource_id=%s",
                (tenant, seat_id),
            )
        ).fetchone()
        effect = {
            "system": "money",
            "changes": [
                dict(
                    collection="seats",
                    id=seat_id,
                    before=active,
                    after=inactive,
                    after_revision=revision["version"],
                )
            ],
        }
        assert await preflight(conn, tenant, effect) is None

    reuse = await submit_reuse(c, order, "peer")
    assert (await decide(c, reuse["id"], reuse["plan_hash"], "procurement", "lead")).is_success
    entry = await interrupted_worker(c, reuse["id"])
    assert entry["outcome_unknown"]
    async with svc.connection() as conn:
        assert await preflight(conn, tenant, effect) == "asset_restore_capacity_unavailable"

    # Isolate the supplier capacity check from grant and frozen-effect lookup;
    # the MCP suite exercises both on the regular restore path.
    async def frozen_effect(*args, **kwargs):
        return effect

    monkeypatch.setattr(asset_operations, "frozen_restoration", frozen_effect)

    def restore_under_stock_lock():
        with store._connect() as conn:
            state = conn.execute(
                "SELECT state FROM mockcorp_state WHERE tenant=%s FOR UPDATE", (tenant,)
            ).fetchone()[0]
            asset_operations.restore(
                conn, state, tenant, {}, "money", None, request, c["holder"][0], None
            )

    before = store.snapshot(tenant)
    with pytest.raises(BusinessError, match="asset_restore_capacity_unavailable"):
        await asyncio.to_thread(restore_under_stock_lock)
    assert store.snapshot(tenant) == before


@pytest.mark.parametrize("field", ["fingerprint", "result_version"])
async def test_b2_rechecks_stop_receipt_before_credit(aftercare, monkeypatch, field):  # noqa: F811
    c = aftercare
    case, review, _, _, _, stop_key = await stopped_case(c)
    tenant, svc = c["tenant"], c["service"]
    resolved = await post(
        c,
        f"/v1/procurement/manual-reviews/{review}/resolve",
        {"expected_version": 1, "decision": "approve", "amount_cents": 4800, "reason": "verified"},
        who="finance",
        key=str(uuid4()),
    )
    assert resolved.is_success, resolved.text
    rid = resolved.json()["execution_request_id"]
    async with svc.connection() as conn:
        row = await svc.row(conn, rid, c["subjects"]["emp"])
    assert (await decide(c, rid, row["plan_hash"], "procurement", "lead")).is_success
    assert await drive(c, rid) == "awaiting_approval"
    assert (await decide(c, rid, row["plan_hash"], "finance", "limited")).is_success

    original = supplier_service._seat_refund
    observed = []

    def check_drift(cursor, state, tenant, payload, key):
        # Inject drift after the grant guard, inside the real supplier stock lock.
        with cursor.connection.transaction(force_rollback=True):
            if field == "fingerprint":
                update = "fingerprint=repeat('0',64)"
            else:
                update = "response=jsonb_set(response,'{result,version}',to_jsonb('drift'::text))"
            assert (
                cursor.execute(
                    f"UPDATE mockcorp_receipts SET {update} WHERE tenant=%s AND key=%s",
                    (tenant, stop_key),
                ).rowcount
                == 1
            )
            observed.append(key)
            return original(cursor, state, tenant, payload, key)

    monkeypatch.setattr(supplier_service, "_seat_refund", check_drift)
    state_before = c["store"].snapshot(tenant)
    ledger_before = (await ledger(c))["items"]
    assert await drive(c, rid) == "blocked"
    [refund_key] = observed
    async with svc.connection() as conn:
        saved = await (
            await conn.execute(
                "SELECT c.status,q.state,q.stop_receipt_key FROM procurement_seat_refund_cases c "
                "JOIN procurement_seat_refund_claims q ON q.case_id=c.id WHERE c.id=%s",
                (case,),
            )
        ).fetchone()
        assert tuple(saved.values()) == ("awaiting_approval", "reserved", stop_key)
        assert not await (
            await conn.execute(
                "SELECT 1 FROM mockcorp_receipts WHERE tenant=%s AND key=%s", (tenant, refund_key)
            )
        ).fetchone()
        rejection = await (
            await conn.execute(
                "SELECT error_code FROM mockcorp_oplog WHERE tenant=%s AND idempotency_key=%s",
                (tenant, refund_key),
            )
        ).fetchone()
        assert rejection == {"error_code": "seat_refund_stop_unproven"}
    assert c["store"].snapshot(tenant) == state_before
    assert (await ledger(c))["items"] == ledger_before


@pytest.mark.parametrize("refund_first", [True, False])
async def test_stock_lock_serializes_bind_and_refund_hold(procurement, refund_first):
    c = procurement
    parent, order = await purchased_unassigned(c)
    money = MockCorp(c["store"], c["store"].settings)
    tenant = c["tenant"]
    user = next(iter(c["store"].snapshot(tenant)["users"]))
    if refund_first:
        locked, release = asyncio.Event(), asyncio.Event()

        async def hold_inventory():
            locked.set()
            await asyncio.wait_for(release.wait(), 10)

        refund = asyncio.create_task(seed_case(c, parent, order, 2, on_locked=hold_inventory))
        await asyncio.wait_for(locked.wait(), 10)
        started = Event()

        def binding():
            started.set()
            return bind(money, tenant, order, user, "race-bind")

        supplier = asyncio.create_task(asyncio.to_thread(binding))
        try:
            assert await asyncio.to_thread(started.wait, 5)
        finally:
            release.set()
        await refund
        assert (await supplier).status == 409
    else:
        locked, release = Event(), Event()

        def hold_inventory(_):
            locked.set()
            assert release.wait(10)

        supplier = asyncio.create_task(
            asyncio.to_thread(
                money.execute,
                tenant,
                "money.bind_seat",
                {"order_id": order, "user_id": user},
                key="race-bind",
                transaction_guard=hold_inventory,
            )
        )
        assert await asyncio.to_thread(locked.wait, 5)
        refund = asyncio.create_task(seed_case(c, parent, order, 2))
        await asyncio.sleep(0)
        release.set()
        assert (await supplier).status == 201
        with pytest.raises(ApprovalError) as exc:
            await refund
        assert exc.value.status == 409
    async with c["service"].connection() as conn:
        claims = await (
            await conn.execute(
                "SELECT units,state FROM procurement_seat_refund_claims WHERE tenant=%s", (tenant,)
            )
        ).fetchall()
    assert claims == ([{"units": 2, "state": "reserved"}] if refund_first else [])
    state = c["store"].snapshot(tenant)
    assert not state["refunds"] and len(state["seats"]) == int(not refund_first)


async def test_single_seat_stop_links_the_receipt_without_financial_effect(aftercare):  # noqa: F811
    c = aftercare
    parent, seat, order = await paid_seat(c)
    svc, tenant = c["service"], c["tenant"]
    handler = svc.current_subject("finance", tenant)
    inv = InventoryService(svc, "isolated-grant-secret", "http://provider", client=c["provider"])
    snapshot = await inv.create(handler, InventoryRequest(person_id="emp"), "Bearer finance")
    [resource] = [
        r for r in snapshot.systems["money"].items if r.id == "user_binding:" + seat["id"]
    ]
    cid = str(uuid4())
    before = c["store"].snapshot(tenant)
    async with svc.session() as (conn, _), conn.transaction():
        original = await (
            await conn.execute(
                "SELECT journal FROM execution_runs WHERE request_id=%s", (parent["id"],)
            )
        ).fetchone()
        keys = {e["operation"]: e["key"] for e in original["journal"]["steps"]}
        selection = dict(
            request_id=parent["id"],
            requester="emp",
            order_id=order["id"],
            seat_id=seat["id"],
            item_id=seat["item"],
            department_id="front",
            holder_person_id="emp",
            reason="Stop unused seat",
            resource_version=resource.version,
            source_plan_hash=parent["plan_hash"],
            payment_receipt_key=keys["money.create_order"],
            delivery_receipt_key=keys["money.bind_seat"],
            delivery_request_id=parent["id"],
        )
        await conn.execute(
            "INSERT INTO procurement_seat_refund_cases (id,tenant,source_request_id,order_id,"
            "requester,business_key,input_hash,reason,payment_receipt_key,source_plan_hash,"
            "seat_units,cap_cents,status) "
            "VALUES (%s,%s,%s,%s,'emp',%s,%s,%s,%s,%s,1,5500,'pending_stop')",
            (
                cid,
                tenant,
                parent["id"],
                order["id"],
                uuid4(),
                digest(selection),
                selection["reason"],
                selection["payment_receipt_key"],
                parent["plan_hash"],
            ),
        )
        claim = await (
            await conn.execute(
                "INSERT INTO procurement_seat_refund_claims "
                "(case_id,tenant,order_id,seat_id,units) VALUES (%s,%s,%s,%s,1) RETURNING id",
                (cid, tenant, order["id"], seat["id"]),
            )
        ).fetchone()
        bound = svc.on_connection(conn)
        prepared = await prepare_seat_stop(
            bound,
            handler,
            case_id=cid,
            claim_id=claim["id"],
            snapshot_id=snapshot.id,
            selection=selection,
        )
        row = await submit_seat_stop(
            bound, handler, case_id=cid, claim_id=claim["id"], prepared=prepared
        )
    step = prepared.plan.steps[0]
    generic = await c["client"].post(
        "/v1/assets/operations/preview",
        headers=auth("finance"),
        json={
            "actions": [
                {"operation": step.operation, "arguments": step.arguments},
                {"operation": step.operation, "arguments": step.arguments},
            ]
        },
    )
    assert generic.status_code == 403, generic.text
    assert (await decide(c, row["id"], row["plan_hash"], "access", "finance")).status_code == 403
    approval = await decide(c, row["id"], row["plan_hash"], "access", "lead")
    assert approval.is_success, approval.text
    c["jobs"].gateway_factory = lambda settings, _: McpToolGateway(
        settings, "Bearer service", authorizer=CallAuthorizer("isolated-grant-secret")
    )
    result = await drive(c, row["id"])
    async with svc.connection() as conn:
        receipt = await (
            await conn.execute(
                "SELECT q.stop_receipt_key,q.state,e.changes,r.response,l.journal "
                "FROM procurement_seat_refund_claims q "
                "JOIN execution_runs l ON l.request_id=q.asset_request_id "
                "LEFT JOIN mockcorp_asset_effects e "
                "ON e.tenant=q.tenant AND e.receipt_key=q.stop_receipt_key "
                "LEFT JOIN mockcorp_receipts r ON r.tenant=e.tenant AND r.key=e.receipt_key "
                "WHERE q.id=%s",
                (claim["id"],),
            )
        ).fetchone()
        assert result == "succeeded", receipt["journal"]
        assert receipt["state"] == "reserved"
        assert await preflight(conn, tenant, receipt) == "asset_restore_capacity_unavailable"
    assert receipt["response"]["result"]["id"] == seat["id"]
    assert receipt["stop_receipt_key"] == receipt["journal"]["steps"][0]["key"]
    assert c["store"].snapshot(tenant) == {
        **before,
        "seats": {seat["id"]: {**seat, "active": False}},
    }
