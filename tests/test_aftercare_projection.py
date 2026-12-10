"""The original purchase, live holder and allocatable balance are independent facts."""

from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from tests.test_aftercare_rebind_intake import aftercare, attach, credentials, form, review
from tests.test_d2_assistant_integration import new, ok, post
from tests.test_p0_p1_http_closure import closed, opa_server
from tests.test_p7_operations_integration import facts
from tests.test_p7_procurement_integration import decide, detail, drive, procurement, submit
from tests.test_t14_paid_allocation_integration import paid_stock
from tests.test_t15_allocation_unknown_verification_integration import (
    allocation_check,
    interrupted_worker,
    submit_reuse,
)

__all__ = ["aftercare", "closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def projection(c, request_id, who="hr"):
    return (await detail(c, request_id, who))["business"]["delivery"]


@pytest.mark.parametrize("settled", [False, True], ids=["ordinary-delivery", "t15-settled"])
async def test_rebind_keeps_delivery_and_paid_capacity(aftercare, settled):
    c = aftercare
    if settled:
        purchase = ok(
            await submit(c, [("ci-seat", 3)], who="hr", expected=16500, assignee_ids=["emp"])
        )
        root = purchase["id"]
        ok(await decide(c, root, purchase["plan_hash"], "procurement", "lead"))
        await interrupted_worker(c, root, committed=True)
        checked = ok(await allocation_check(c, root))
        assert checked["verification"]["outcome"] == "verified_delivered"
        [order] = checked["procurement_result"]["orders"]
    else:
        root, order = await paid_stock(c, assigned=["emp"])
    before = await projection(c, root)
    [delivery] = before["historical_deliveries"]
    seat = delivery["seat_id"]
    assert delivery == {
        "seat_id": seat,
        "order_id": order,
        "item_id": "ci-seat",
        "person_id": "emp",
        "source_request_id": root,
    }
    assert before["current_holders"] == [
        {
            "seat_id": seat,
            "order_id": order,
            "item_id": "ci-seat",
            "person_id": "emp",
            "status": "verified",
        }
    ]
    assert before["allocatable_remaining"] == {"quantity": 2, "reason": None}
    readonly = await projection(c, root, "lead")
    assert readonly["allocatable_remaining"] == {
        "quantity": None,
        "reason": "procurement_revision_requester_required",
    }
    supplier = await facts(c, root)

    sid = await new(c, "procurement", "hr")
    await attach(c, sid, root)
    _, selection = await form(c, sid, receiver="peer", who="hr")
    path = f"/{sid}/seat-rebind"
    preview = ok(await post(c, path + "/preview", selection, "hr"))
    receipt = ok(await post(c, path, {**selection, "confirmation": preview["confirmation"]}, "hr"))
    if receipt["status"] == "pending_asset_review":
        case_path = f"/v1/procurement/seat-rebinds/{receipt['case_id']}"
        handler = ok(await review(c, case_path, {"preview": True}))
        receipt = ok(
            await review(c, case_path, {"confirmation": handler["confirmation"]}, key=str(uuid4()))
        )
    assert receipt["status"] == "submitted"
    child = receipt["request_ref"]["id"]
    credentials(c, "plain_finance", capabilities=["finance.approve", "inventory.finance"])
    child_view = await detail(c, child, "plain_finance")
    ok(await decide(c, child, child_view["plan_hash"], "access", "plain_finance"))
    assert await drive(c, child) == "succeeded"

    after = await projection(c, root)
    assert after["historical_deliveries"] == before["historical_deliveries"]
    assert after["current_holders"] == [dict(before["current_holders"][0], person_id="peer")]
    assert after["allocatable_remaining"] == before["allocatable_remaining"]
    assert after["delivered_seats"] == 1
    committed = await facts(c, root)
    assert committed["ledger"] == supplier["ledger"]
    assert committed["supplier"]["orders"] == supplier["supplier"]["orders"]

    # The inventory row alone is insufficient, even if the person is mapped.
    async with c["service"].connection() as conn:
        await conn.execute(
            "DELETE FROM mockcorp_asset_effects WHERE tenant=%s AND request_id=%s",
            (c["tenant"], child),
        )
    broken = await projection(c, root)
    assert broken["historical_deliveries"] == before["historical_deliveries"]
    assert broken["current_holders"] == [
        dict(after["current_holders"][0], person_id=None, status="unverified")
    ]
    assert broken["allocatable_remaining"] == {
        "quantity": None,
        "reason": "procurement_retained_effect_changed",
    }


async def test_inflight_independent_reuse_debits_original_balance(procurement):
    c = procurement
    root, order = await paid_stock(c, assigned=["emp"])
    before = await projection(c, root)
    assert before["allocatable_remaining"] == {"quantity": 2, "reason": None}
    child = await submit_reuse(c, order, "peer")
    ok(await decide(c, child["id"], child["plan_hash"], "procurement", "lead"))
    await interrupted_worker(c, child["id"])
    after = await projection(c, root)
    assert after["historical_deliveries"] == before["historical_deliveries"]
    assert after["current_holders"] == before["current_holders"]
    assert after["allocatable_remaining"] == {"quantity": 1, "reason": None}


async def test_paid_amount_does_not_make_changed_department_stock_allocatable(procurement):
    c = procurement
    root, order = await paid_stock(c, assigned=["emp"])
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE mockcorp_asset_metadata SET data=jsonb_set(data,'{cost_department_id}',%s) "
            "WHERE tenant=%s AND system='money' AND resource_id=%s",
            (Jsonb("back"), c["tenant"], order),
        )
    view = await detail(c, root, "hr")
    assert view["business"]["delivery"]["allocatable_remaining"] == {
        "quantity": None,
        "reason": "procurement_reuse_license_unqualified",
    }
    assert view["business"]["payments"]["confirmed_paid_cents"] == 16500
