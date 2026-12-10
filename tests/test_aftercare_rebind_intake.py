"""Real HTTP, policy, supplier inventory and transaction tests for seat rebind intake."""

import asyncio
from uuid import uuid4

import pytest
import pytest_asyncio
from apps.api.assets import get_inventory_service
from core.assets.service import InventoryService
from psycopg.types.json import Jsonb

from tests.test_d2_assistant_integration import BASE, new, ok, post
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_operations_integration import facts
from tests.test_p7_procurement_integration import decide, drive, procurement, submit
from tests.test_t12_revision_integration import employee_turn
from tests.test_t14_paid_allocation_integration import batch_body, deliver_batch, paid_stock

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration
P = "/v1/procurement"
STALE = "confirmed_plan_changed_or_expired"


def credentials(c, person, **updates):
    prev = c["holder"][0]
    next_settings = prev.model_copy(
        update={
            "auth_credentials": [
                x.model_copy(update=updates) if x.user_id == person else x
                for x in prev.auth_credentials
            ]
        }
    )
    c["holder"][0] = c["api"].state.settings = next_settings
    return prev


@pytest_asyncio.fixture
async def aftercare(procurement):
    c = procurement
    settings = c["holder"][0]
    finance = next(x for x in settings.auth_credentials if x.user_id == "finance")
    credentials(c, "finance", capabilities=[*finance.capabilities, "finance.preview_balance"])
    inventory = InventoryService(
        c["service"],
        settings.provider_grant_secret.get_secret_value(),
        "http://provider",
        client=c["provider"],
    )
    c["api"].dependency_overrides[get_inventory_service] = lambda: inventory
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE mockcorp_accounts SET data=data||'{\"receive_eligible\":true}' "
            "WHERE tenant=%s AND system='money'",
            (c["tenant"],),
        )
    return c


async def attach(c, sid, rid):
    # The assistant index identifies a legitimate already submitted request, not a supplier proof.
    async with c["service"].connection() as conn:
        await conn.execute(
            "INSERT INTO assistant_submissions "
            "(session_id,business_key,confirmation_id,proposal_digest,request_kind,request_id) "
            "VALUES(%s,%s,%s,'test:submitted','approval',%s)",
            (sid, uuid4(), uuid4(), rid),
        )


async def purchase(c, person, *, who="emp"):
    row = ok(await submit(c, [("ci-seat", 1)], who=who, expected=5500, assignee_ids=[person]))
    ok(await decide(c, row["id"], row["plan_hash"], "procurement", "lead"))
    assert await drive(c, row["id"]) == "succeeded"
    return row["id"]


async def employee_source(c):
    # A former team lead purchased for a colleague. Today's employee authority is
    # self-only, regardless of what was permitted when the purchase was made.
    before = credentials(c, "emp", role="team_lead")
    try:
        rid = await purchase(c, "peer")
    finally:
        c["holder"][0] = c["api"].state.settings = before
    sid = await new(c, "procurement")
    await attach(c, sid, rid)
    return sid, rid


async def discover(c, sid, *, rid=None, intent="seat_rebind", who="emp"):
    return await c["client"].get(
        f"{BASE}/{sid}/seat-aftercare",
        headers=auth(who),
        params={"intent": intent, **({"request_id": rid} if rid else {})},
    )


async def form(c, sid, *, receiver="emp", who="emp"):
    read = ok(await discover(c, sid, who=who))
    [order] = read["orders"]
    [seat] = order["seats"]
    assert len(seat["resource_version"]) == 64
    return read, dict(
        request_id=read["request_id"],
        order_id=order["order_id"],
        seat_id=seat["seat_id"],
        receiver_person_id=receiver,
        reason="错绑后仍需使用",
    )


async def review(c, case_path, data, who="finance", key=None):
    return await c["client"].post(
        case_path, headers={**auth(who), **({"Idempotency-Key": key} if key else {})}, json=data
    )


async def counts(c):
    async with c["service"].connection() as conn:
        return await (
            await conn.execute(
                "SELECT (SELECT count(*) FROM approval_requests WHERE tenant=%s) AS approvals, "
                "(SELECT count(*) FROM procurement_seat_rebind_cases WHERE tenant=%s) AS cases, "
                "(SELECT count(*) FROM asset_inventory_snapshots WHERE tenant=%s) AS inventories",
                (c["tenant"],) * 3,
            )
        ).fetchone()


async def test_employee_intake_then_authorized_handler_confirms(aftercare):
    c = aftercare
    sid, rid = await employee_source(c)
    before = await counts(c)
    supplier = await facts(c, rid)
    for text, intent in (
        ("席位绑错了，改绑，不退款", "seat_rebind"),
        ("这席换给周宁", "seat_rebind"),
        ("把这个席位换给周宁", "seat_rebind"),
        ("将这席换给周宁", "seat_rebind"),
        ("我要给这个席位退款", "seat_refund"),
    ):
        turn = await employee_turn(c, sid, text)
        assert turn["seat_aftercare"] == {"intent": intent}
        assert turn["procurement_read_only"] is True
    refund = ok(await discover(c, sid, intent="seat_refund"))
    assert refund["status"] == "ready"
    assert refund["orders"]
    assert refund["cases"] == []
    assert await counts(c) == before
    read, selection = await form(c, sid)
    assert read["route"] == "asset_review"
    assert read["orders"][0]["seats"][0]["holder_person_id"] is None
    assert [x["person_id"] for x in read["receivers"]] == ["emp"]
    assert "paid_cents" not in str(read) and "receipt_key" not in str(read)
    path = f"/{sid}/seat-rebind"
    preview = ok(await post(c, path + "/preview", selection))
    assert preview["route"] == "asset_review" and preview["selection"]["holder_person_id"] is None
    assert await counts(c) == before
    assert (
        await post(c, path + "/preview", {**selection, "holder_person_id": "peer"})
    ).status_code == 422
    token = {"confirmation": preview["confirmation"]}
    key = str(uuid4())
    a, b = await asyncio.gather(*(post(c, path, {**selection, **token}, key=key) for _ in range(2)))
    receipt = ok(a)
    assert ok(b) == receipt
    assert receipt["status"] == "pending_asset_review"
    assert receipt["request_ref"] == {"kind": "seat_rebind_case", "id": receipt["case_id"]}
    assert await counts(c) == {**before, "cases": before["cases"] + 1}
    assert (await facts(c, rid))["supplier"] == supplier["supplier"]
    mismatch = await post(c, path, {**selection, **token, "reason": "changed"}, key=key)
    assert (mismatch.status_code, mismatch.json()["detail"]) == (409, "seat_rebind_key_conflict")
    case_path = f"{P}/seat-rebinds/{receipt['case_id']}"
    case = ok(await c["client"].get(case_path, headers=auth("emp")))
    assert not case["can_preview"] and case["selection"]["holder_person_id"] is None
    assert (await review(c, case_path, {"preview": True}, "emp")).status_code == 403
    assert (await c["client"].get(case_path, headers=auth("back_emp"))).status_code in (403, 404)
    cases = ok(await c["client"].get(f"{P}/requests/{rid}/seat-rebinds", headers=auth("finance")))
    [item] = cases["items"]
    assert item["case_id"] == receipt["case_id"] and item["can_preview"]
    assert await counts(c) == {**before, "cases": before["cases"] + 1}
    handler_preview = ok(await review(c, case_path, {"preview": True}))
    assert handler_preview["route"] == "direct"
    assert handler_preview["selection"]["holder_person_id"] == "peer"
    assert await counts(c) == {
        **before,
        "cases": before["cases"] + 1,
        "inventories": before["inventories"] + 1,
    }
    stale = await review(c, case_path, token, key=str(uuid4()))
    assert (stale.status_code, stale.json()["detail"]) == (409, STALE)
    key2 = str(uuid4())
    confirmation = {"confirmation": handler_preview["confirmation"]}
    assert (await review(c, case_path, confirmation)).status_code == 422
    result = ok(await review(c, case_path, confirmation, key=key2))
    assert result["status"] == "submitted" and result["request_ref"]["kind"] == "approval"
    assert ok(await review(c, case_path, confirmation, key=key2)) == result
    changed = await review(c, case_path, token, key=key2)
    assert (changed.status_code, changed.json()["detail"]) == (409, "seat_rebind_key_conflict")
    async with c["service"].connection() as conn:
        row = await (
            await conn.execute(
                "SELECT requester,snapshot FROM approval_requests WHERE id=%s",
                (result["request_ref"]["id"],),
            )
        ).fetchone()
        assert row["requester"] == "finance"
        [step] = row["snapshot"]["plan"]["steps"]
        assert step["operation"] == "money.rebind_seat"
        assert (
            step["arguments"]["expected_version"]
            == read["orders"][0]["seats"][0]["resource_version"]
        )
        assert await (
            await conn.execute("SELECT id FROM approval_requests WHERE id=%s", (rid,))
        ).fetchone()
    after = await facts(c, rid)
    assert all(after[k] == supplier[k] for k in ("supplier", "ledger", "receipts"))
    original_settings = c["holder"][0]
    finance = next(x for x in original_settings.auth_credentials if x.user_id == "finance")
    credentials(
        c,
        "finance",
        capabilities=[x for x in finance.capabilities if x != "finance.preview_balance"],
    )
    assert (await review(c, case_path, confirmation, key=key2)).status_code == 403


async def test_qualified_requester_direct_and_stale_selection(aftercare):
    c = aftercare
    rid = await purchase(c, "peer", who="finance")
    sid = await new(c, "procurement", "finance")
    await attach(c, sid, rid)
    before = await counts(c)
    read, selection = await form(c, sid, who="finance")
    assert read["route"] == "direct"
    path = f"/{sid}/seat-rebind"
    preview = ok(await post(c, path + "/preview", selection, "finance"))
    assert preview["route"] == "direct"
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE asset_account_links SET version=version+1 WHERE tenant=%s "
            "AND person_id='emp' AND system='money'",
            (c["tenant"],),
        )
    key = str(uuid4())
    rebind = {**selection, "confirmation": preview["confirmation"]}
    stale = await post(c, path, rebind, "finance", key)
    assert (stale.status_code, stale.json()["detail"]) == (409, STALE)
    assert await counts(c) == {**before, "inventories": before["inventories"] + 1}
    preview = ok(await post(c, path + "/preview", selection, "finance"))
    rebind["confirmation"] = preview["confirmation"]
    result = ok(await post(c, path, rebind, "finance", key))
    assert result["status"] == "submitted" and result["request_ref"]["kind"] == "approval"
    assert ok(await post(c, path, rebind, "finance", key)) == result
    assert await counts(c) == {
        "approvals": before["approvals"] + 1,
        "cases": before["cases"] + 1,
        "inventories": before["inventories"] + 2,
    }
    async with c["service"].connection() as conn:
        await conn.execute("DELETE FROM assistant_submissions WHERE session_id=%s", (sid,))
    assert (await post(c, path, rebind, "finance", key)).status_code == 403


async def test_forged_source_unknown_and_missing_mapping_do_not_create_cases(aftercare):
    c = aftercare
    sid, rid = await employee_source(c)
    _, selection = await form(c, sid)
    path = f"/{sid}/seat-rebind"
    other = ok(await submit(c, [("design-seat", 1)], who="hr", expected=259900))["id"]
    before = await counts(c)
    denied = await post(c, path + "/preview", {**selection, "request_id": other})
    assert denied.status_code == 403
    fake_seat = await post(c, path + "/preview", {**selection, "seat_id": "unproven"})
    assert fake_seat.status_code == 409
    preview = ok(await post(c, path + "/preview", selection))
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE asset_account_links SET status='disputed' WHERE tenant=%s "
            "AND person_id='emp' AND system='money'",
            (c["tenant"],),
        )
    blocked = await post(c, path, {**selection, "confirmation": preview["confirmation"]})
    assert blocked.status_code in (403, 409)
    assert ok(await discover(c, sid))["status"] == "blocked"
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE asset_account_links SET status='confirmed' WHERE tenant=%s "
            "AND person_id='emp' AND system='money'",
            (c["tenant"],),
        )
        [journal] = await (
            await conn.execute("SELECT journal FROM execution_runs WHERE request_id=%s", (rid,))
        ).fetchall()
        steps = journal["journal"]["steps"]
        next(x for x in steps if x["operation"] == "money.bind_seat")["outcome_unknown"] = True
        await conn.execute(
            "UPDATE execution_runs SET journal=%s WHERE request_id=%s",
            (Jsonb(journal["journal"]), rid),
        )
    unknown = ok(await discover(c, sid))
    assert unknown["status"] == "blocked"
    assert unknown["allocation_check_url"] == f"{P}/requests/{rid}/allocation-check"
    assert (await post(c, path + "/preview", selection)).status_code == 409
    assert await counts(c) == before


async def test_source_disambiguation_and_reuse_not_original(aftercare):
    c = aftercare
    root, order = await paid_stock(c)
    batch = await deliver_batch(c, root, batch_body(order, ["emp"]))
    sid = await new(c, "procurement", "hr")
    for rid in (root, batch):
        await attach(c, sid, rid)
    read = ok(await discover(c, sid, who="hr"))
    assert read["status"] == "choose_request" and read["orders"] == []
    batch_read = ok(await discover(c, sid, who="hr", rid=batch))
    assert batch_read["status"] == "blocked" and batch_read["orders"] == []
    root_read = ok(await discover(c, sid, who="hr", rid=root))
    assert root_read["status"] == "ready"
    assert root_read["orders"][0]["seats"][0]["holder_person_id"] == "emp"
