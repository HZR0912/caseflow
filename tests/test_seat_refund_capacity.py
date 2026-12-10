"""Seat refund reservations and settlements share the live paid-stock budget."""

from uuid import uuid4

import pytest
from core.errors import ApprovalError
from core.graph.contracts import PlanStep
from core.procurement import intake
from core.procurement.receipt_evidence import CHANGED, seat_readback
from core.procurement.seat_capacity import CONTRADICTION
from core.tools.execution import idempotency_key
from core.tools.preview_auth import digest
from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb

from tests.test_p0_p1_http_closure import closed, opa_server
from tests.test_p7_completion_integration import post
from tests.test_p7_procurement_integration import decide, drive, procurement
from tests.test_t14_paid_allocation_integration import batch_body, paid_stock
from tests.test_t15_allocation_unknown_verification_integration import (
    interrupted_worker,
    submit_reuse,
)

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def lock_stock(conn, c):
    return (
        await (
            await conn.execute(
                "SELECT state FROM mockcorp_state WHERE tenant=%s FOR UPDATE", (c["tenant"],)
            )
        ).fetchone()
    )["state"]


async def add_case(conn, source, order, units):
    case = uuid4()
    await conn.execute(
        "INSERT INTO procurement_seat_refund_cases "
        "(id,tenant,source_request_id,order_id,requester,business_key,input_hash,reason,"
        "payment_receipt_key,source_plan_hash,seat_units,cap_cents,status) "
        "SELECT %s,tenant,id,%s,requester,%s,'input','return unused capacity','payment',"
        "plan_hash,%s,%s,'pending_stop' FROM approval_requests WHERE id=%s",
        (case, order, uuid4(), units, units * 5500, source),
    )
    return case


async def claim(conn, c, case, order, seat=None, units=1, state="reserved"):
    await conn.execute(
        "INSERT INTO procurement_seat_refund_claims (case_id,tenant,order_id,seat_id,units,state) "
        "VALUES (%s,%s,%s,%s,%s,%s)",
        (case, c["tenant"], order, seat, units, state),
    )


async def set_order(conn, c, order, value):
    await conn.execute(
        "UPDATE mockcorp_state SET state=jsonb_set(state,ARRAY['orders',%s],%s) WHERE tenant=%s",
        (order, Jsonb(value), c["tenant"]),
    )


async def usage(conn, c, order):
    return (await intake.license_usage(conn, c["tenant"], [order]))[order]


async def record_stop(conn, c, source, case, seat, *, wrong_resource=False):
    """Seed the committed supplier evidence prefix independently of the stop executor."""
    tenant, seat_id = c["tenant"], seat["id"]
    original = await (
        await conn.execute(
            "SELECT key FROM mockcorp_receipts WHERE tenant=%s AND status_code=201 "
            "AND response->>'operation'='money.bind_seat' AND response->'result'->>'id'=%s",
            (tenant, seat_id),
        )
    ).fetchone()
    stop = PlanStep(
        id="asset_0",
        operation="money.unbind_seat",
        risk="high",
        reversibility="irreversible",
        rollback="No automatic rollback",
        arguments={
            "expected_version": digest([1, seat]),
            "resource_id": "user_binding:other" if wrong_resource else f"user_binding:{seat_id}",
            "snapshot_id": str(uuid4()),
            "person_id": "emp",
            "source_account_id": seat["user_id"],
            "case_digest": digest(str(case)),
        },
    )
    [claim_row] = await (
        await conn.execute(
            "SELECT id FROM procurement_seat_refund_claims WHERE case_id=%s", (case,)
        )
    ).fetchall()
    handler, child = "finance", str(uuid4())
    snapshot = {
        "asset_mode": "asset_operations_v1",
        "plan": {"steps": [stop.model_dump(mode="json")]},
        "seat_aftercare": {
            "kind": "refund_stop",
            "case_id": str(case),
            "handler": handler,
            "claim_id": claim_row["id"],
            "selection": {
                "request_id": source,
                "requester": "hr",
                "order_id": seat["order_id"],
                "seat_id": seat_id,
                "item_id": seat["item"],
                "delivery_receipt_key": original["key"],
            },
        },
    }
    plan_hash = digest(snapshot)
    key = idempotency_key(tenant, child, plan_hash, stop, stop.arguments)
    changes = [
        {
            "collection": "seats",
            "id": seat_id,
            "before": seat,
            "after": dict(seat, active=False),
            "after_revision": 2,
        }
    ]
    version = digest(changes)
    await conn.execute(
        "INSERT INTO approval_requests(id,tenant,requester,creation_key,input_hash,plan_hash,"
        "snapshot,status,expires_at) VALUES (%s,%s,%s,%s,%s,%s,%s,'succeeded',now())",
        (child, tenant, handler, child, plan_hash, plan_hash, Jsonb(snapshot)),
    )
    await conn.execute(
        "INSERT INTO approval_gates(request_id,gate_id,tenant,ordinal,contract,contract_digest,"
        "status,decision,expires_at) VALUES (%s,'access',%s,1,%s,%s,'completed',%s,now())",
        (
            child,
            tenant,
            Jsonb({"required_capabilities": ["finance.approve"]}),
            plan_hash,
            Jsonb(
                {
                    "decision": "approve",
                    "gate_id": "access",
                    "actor": "security",
                    "plan_hash": plan_hash,
                }
            ),
        ),
    )
    await conn.execute(
        "INSERT INTO mockcorp_asset_effects(tenant,receipt_key,operation,request_id,resource_id,"
        "system,person_id,changes,after_version) VALUES (%s,%s,%s,%s,%s,'money','emp',%s,%s)",
        (tenant, key, stop.operation, child, f"user_binding:{seat_id}", Jsonb(changes), version),
    )
    await conn.execute(
        "INSERT INTO mockcorp_receipts(tenant,key,fingerprint,status_code,response) "
        "VALUES (%s,%s,%s,200,%s)",
        (
            tenant,
            key,
            digest({"operation": stop.operation, "payload": stop.arguments}),
            Jsonb(
                {
                    "operation": stop.operation,
                    "dry_run": False,
                    "diff": changes,
                    "result": {"id": seat_id, "version": version},
                }
            ),
        ),
    )
    await conn.execute(
        "UPDATE procurement_seat_refund_claims SET asset_request_id=%s,stop_receipt_key=%s "
        "WHERE case_id=%s",
        (child, key, case),
    )
    return original["key"]


async def test_partial_refund_keeps_one_live_unit_for_reuse(procurement):
    c = procurement
    source, order = await paid_stock(c, quantity=2, assigned=["emp"])
    async with c["service"].connection() as conn, conn.transaction():
        stock = await lock_stock(conn, c)
        [seat] = [s for s in stock["seats"].values() if s["order_id"] == order]
        case = await add_case(conn, source, order, 1)
        await claim(conn, c, case, order, seat["id"])
        overlapping = await add_case(conn, source, order, 1)
        with pytest.raises(UniqueViolation):
            async with conn.transaction():
                await claim(conn, c, overlapping, order, seat["id"])
        pending = await usage(conn, c, order)
        assert (pending["occupied"], pending["pending_refund"]) == (1, 0)
        assert intake.free_license_seats(2, pending) == 1
        await conn.execute(
            "UPDATE mockcorp_state SET state=jsonb_set(state,ARRAY['seats',%s,'active'],'false') "
            "WHERE tenant=%s",
            (seat["id"], c["tenant"]),
        )
        stopped = await usage(conn, c, order)
        assert (stopped["occupied"], stopped["pending_refund"]) == (0, 1)
        assert intake.free_license_seats(2, stopped) == 1
        bind_key = await record_stop(conn, c, source, case, seat)
        with pytest.raises(ApprovalError) as active_only:
            await seat_readback(conn, c["tenant"], seat, bind_key)
        assert active_only.value.detail == CHANGED
        assert await seat_readback(conn, c["tenant"], seat, bind_key, allow_inactive=True) == (
            dict(seat, active=False),
            2,
        )
        with pytest.raises(ApprovalError) as unrelated_bind:
            await seat_readback(conn, c["tenant"], seat, "unrelated", allow_inactive=True)
        assert unrelated_bind.value.detail == CHANGED

    # Model the supplier's atomic settlement; B-Provider's integration covers the write itself.
    async with c["service"].connection() as conn, conn.transaction():
        stock = await lock_stock(conn, c)
        await conn.execute(
            "UPDATE procurement_seat_refund_claims SET state='refunded' WHERE case_id=%s", (case,)
        )
        await set_order(
            conn,
            c,
            order,
            dict(
                stock["orders"][order],
                refunded_cents=4000,
                refunded_seat_count=1,
                refunded_seat_ids=[seat["id"]],
            ),
        )
        refunded = await usage(conn, c, order)
        assert (refunded["reserved"], refunded["pending_refund"], refunded["refunded_count"]) == (
            0,
            0,
            1,
        )
        assert intake.free_license_seats(2, refunded) == 1

    reuse = await submit_reuse(c, order, "peer")
    assert (await decide(c, reuse["id"], reuse["plan_hash"], "procurement", "lead")).is_success
    assert await drive(c, reuse["id"]) == "succeeded"
    async with c["service"].connection() as conn:
        allocated = await usage(conn, c, order)
        assert (allocated["occupied"], allocated["reserved"], allocated["refunded_count"]) == (
            1,
            0,
            1,
        )
        assert intake.free_license_seats(2, allocated) == 0
    body = batch_body(order, ["lead"])
    del body["allocation_order_id"]
    denied = await post(c, "/v1/procurement/requests", body, who="hr")
    assert denied.status_code == 409
    assert denied.json()["detail"] == "procurement_reuse_license_capacity_changed"


@pytest.mark.parametrize("fault", ["missing-stop", "fingerprint", "wrong-resource", "t15-check"])
async def test_unknown_bind_refund_overlap_requires_exact_stop_proof(procurement, fault):
    c = procurement
    source, order = await paid_stock(c, quantity=2)
    reuse = await submit_reuse(c, order, "emp")
    department = reuse["snapshot"]["procurement"]["department_id"]
    assert (await decide(c, reuse["id"], reuse["plan_hash"], "procurement", "lead")).is_success
    entry = await interrupted_worker(c, reuse["id"], committed=True)
    async with c["service"].connection() as conn, conn.transaction():
        stock = await lock_stock(conn, c)
        [seat] = [s for s in stock["seats"].values() if s["order_id"] == order]
        case = await add_case(conn, source, order, 1)
        await claim(conn, c, case, order, seat["id"])
        await conn.execute(
            "UPDATE mockcorp_state SET state=jsonb_set(state,ARRAY['seats',%s,'active'],'false') "
            "WHERE tenant=%s",
            (seat["id"], c["tenant"]),
        )
        if fault != "missing-stop":
            bind_key = await record_stop(
                conn, c, source, case, seat, wrong_resource=fault == "wrong-resource"
            )
            assert bind_key == entry["key"]
        if fault in {"fingerprint", "t15-check"}:
            assert intake.free_license_seats(2, await usage(conn, c, order)) == 1
        if fault == "fingerprint":
            await conn.execute(
                "UPDATE mockcorp_receipts SET fingerprint=repeat('0',64) WHERE tenant=%s "
                "AND key=(SELECT stop_receipt_key FROM procurement_seat_refund_claims "
                "WHERE case_id=%s)",
                (c["tenant"], case),
            )
        elif fault == "t15-check":
            # A contradictory missing-receipt check must not release a proven debit.
            await conn.execute(
                "INSERT INTO workflow_events "
                "(tenant,request_id,event_key,step_id,actor,status,summary) "
                "VALUES (%s,%s,%s,%s,'hr','verified_not_committed',%s)",
                (
                    c["tenant"],
                    reuse["id"],
                    f"allocation_check:{entry['step_id']}",
                    entry["step_id"],
                    Jsonb(
                        {
                            "receipt_key": entry["key"],
                            "step_id": entry["step_id"],
                            "order_id": order,
                            "item_id": seat["item"],
                        }
                    ),
                ),
            )
        if fault in {"fingerprint", "wrong-resource"}:
            with pytest.raises(ApprovalError) as readback:
                await seat_readback(conn, c["tenant"], seat, bind_key, allow_inactive=True)
            assert readback.value.detail == CHANGED
        with pytest.raises(ApprovalError) as capacity:
            await intake.reusable_license(conn, c["tenant"], department, order, "ci-seat", 1)
        assert (capacity.value.status, capacity.value.detail) == (409, CONTRADICTION)


@pytest.mark.parametrize("legacy", [True, False], ids=["legacy-frozen", "all-units-refunded"])
async def test_frozen_or_fully_refunded_order_cannot_be_reused(procurement, legacy):
    c = procurement
    source, order = await paid_stock(c, quantity=2)
    async with c["service"].connection() as conn, conn.transaction():
        stock = await lock_stock(conn, c)
        value = dict(stock["orders"][order], refunded_cents=4000)
        if not legacy:
            case = await add_case(conn, source, order, 2)
            await claim(conn, c, case, order, units=2, state="refunded")
            value.update(refunded_seat_count=2, refunded_seat_ids=[])
        await set_order(conn, c, order, value)
        frozen = await usage(conn, c, order)
        assert frozen["legacy_frozen"] is legacy
        assert frozen["refunded_count"] == (0 if legacy else 2)
        assert intake.free_license_seats(2, frozen) == 0
        with pytest.raises(ApprovalError) as caught:
            await intake.reusable_license(conn, c["tenant"], "eng", order, "ci-seat", 1)
        assert caught.value.detail == "procurement_reuse_license_unqualified"


async def test_unassigned_hold_is_subtracted_and_negative_capacity_is_contradiction(procurement):
    c = procurement
    source, order = await paid_stock(c, quantity=2, assigned=["emp"])
    async with c["service"].connection() as conn, conn.transaction():
        await lock_stock(conn, c)
        case = await add_case(conn, source, order, 1)
        await claim(conn, c, case, order)
        held = await usage(conn, c, order)
        assert (held["occupied"], held["pending_refund"]) == (1, 1)
        assert intake.free_license_seats(2, held) == 0
        with pytest.raises(UniqueViolation):
            async with conn.transaction():
                await claim(conn, c, case, order)
        overflow = await add_case(conn, source, order, 1)
        await claim(conn, c, overflow, order)
        bad = await usage(conn, c, order)
        with pytest.raises(ApprovalError) as caught:
            intake.free_license_seats(2, bad)
        assert (caught.value.status, caught.value.detail) == (409, CONTRADICTION)
