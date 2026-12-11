"""Single-finance company seat-refund lifecycle with actual directory credentials."""

from hashlib import sha256

import pytest
from apps.api.assets import get_inventory_service
from apps.api.auth import subject_from_credential
from core.assets.service import InventoryService
from core.tools.grant import CallAuthorizer
from core.tools.mcp_gateway import McpToolGateway
from scripts.procurement_company_directory import prepare_company_directory

from tests.test_aftercare_rebind_intake import credentials, discover
from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401
from tests.test_p7_completion_integration import post
from tests.test_p7_procurement_integration import decide, drive, submit
from tests.test_p7_procurement_integration import procurement as procurement
from tests.test_seat_refund_intake import projection, source

pytestmark = pytest.mark.integration
EMP = "employee_01"
BUYER = "manager_01"
FIN = "finance_01"
LEAD = "senior_manager_01"


def ok(response):
    assert response.is_success, response.text
    return response.json()


async def install_company(c):
    roster = await prepare_company_directory(c)
    assert [x.user_id for x in roster if x.role == "finance"] == [FIN]
    settings = c["holder"][0]
    roster = [
        x.model_copy(update={"token_sha256": sha256(x.user_id.encode()).hexdigest()})
        if x.user_id != "service"
        else x
        for x in roster
    ]
    c["holder"][0] = c["api"].state.settings = settings.model_copy(
        update={"auth_credentials": roster}
    )
    c["subjects"] = {x.user_id: subject_from_credential(x) for x in roster}
    inventory = InventoryService(
        c["service"],
        settings.provider_grant_secret.get_secret_value(),
        "http://provider",
        client=c["provider"],
    )
    c["api"].dependency_overrides[get_inventory_service] = lambda: inventory
    c["jobs"].gateway_factory = lambda settings, _: McpToolGateway(
        settings, "Bearer service", authorizer=CallAuthorizer("isolated-grant-secret")
    )


async def purchase(c, bound):
    quantity = 1 if bound else 2
    row = ok(
        await submit(
            c,
            [("ci-seat", quantity)],
            who=BUYER,
            expected=5500 * quantity,
            assignee_ids=[EMP] if bound else [],
        )
    )
    ok(await decide(c, row["id"], row["plan_hash"], "procurement", LEAD))
    assert await drive(c, row["id"]) == ("succeeded" if bound else "blocked")
    state = c["store"].snapshot(c["tenant"])
    [order] = state["orders"]
    return row, order, list(state["seats"])


async def request_refund(c, row, order, seats):
    sid, path, form = await source(
        c, row, order, who=BUYER, seat_ids=seats, unassigned_count=0 if seats else 1
    )
    if seats:
        # A known inventory eligibility flag must not qualify new rebind receivers.
        options = ok(await discover(c, sid, who=BUYER, intent="seat_rebind"))
        assert options["orders"][0]["seats"][0]["seat_id"] == seats[0]
        assert options["receivers"] == []
    preview = ok(await post(c, path + "/preview", form, who=BUYER))
    assert preview["route"] == ("b2" if seats else "b1")
    assert preview["cap_cents"] == 5500
    body = {**form, "confirmed_digest": preview["confirmed_digest"]}
    return ok(await post(c, path, body, who=BUYER))


async def todo(c, rid, expected):
    result = ok(await c["client"].get("/v1/approval-requests", headers=auth(FIN)))
    [row] = [r for r in result["items"] if r["id"] == rid]
    assert row.get("seat_refund_todo") == expected
    assert row.get("can_decide") is False


async def settle(c, rid):
    row = ok(await c["client"].get(f"/v1/approval-requests/{rid}", headers=auth(BUYER)))
    plan = row["plan_hash"]
    for actor in (BUYER, FIN):
        assert (await decide(c, rid, plan, "procurement", actor)).status_code == 403
    ok(await decide(c, rid, plan, "procurement", LEAD))
    assert await drive(c, rid) == "awaiting_approval"
    ok(await decide(c, rid, plan, "finance", FIN))
    async with c["service"].connection() as conn:
        gate = await (
            await conn.execute(
                "SELECT credential FROM approval_gates WHERE request_id=%s AND gate_id='finance'",
                (rid,),
            )
        ).fetchone()
    grant = c["service"].cipher.open_grant(
        gate["credential"], tenant=c["tenant"], request_id=rid, plan_hash=plan
    )
    assert (grant.approved_by, grant.authorized_by) == (FIN, BUYER)
    assert await drive(c, rid) == "succeeded"


async def test_company_b1(procurement):
    c = procurement
    await install_company(c)
    row, order, seats = await purchase(c, False)
    refund = await request_refund(c, row, order, seats)
    assert refund["status"] == "awaiting_approval"
    await settle(c, refund["refund_request_id"])
    state = c["store"].snapshot(c["tenant"])
    assert state["orders"][order]["refunded_cents"] == 5500
    assert len(state["refunds"]) == 1


async def test_company_b2(procurement):
    c = procurement
    await install_company(c)
    row, order, seats = await purchase(c, True)
    rid = row["id"]
    [seat] = seats
    refund = await request_refund(c, row, order, seats)
    assert refund["status"] == "pending_stop"
    url = f"/v1/assistant/seat-refund-cases/{refund['case_id']}/stops/{seat}"
    await todo(c, rid, {"pending_stops": 1, "pending_reviews": 0})
    view = ok(await projection(c, rid, who=FIN))["cases"][0]["stops"][0]
    assert view["can_handle_stop"] and view["handle_url"] == url
    finance = c["subjects"][FIN]
    saved_settings = credentials(
        c, FIN, capabilities=[x for x in finance.capabilities if x != "finance.preview_balance"]
    )
    await todo(c, rid, None)
    assert not ok(await projection(c, rid, who=FIN))["cases"][0]["stops"][0]["can_handle_stop"]
    assert (await c["client"].get(url, headers=auth(FIN))).status_code == 403
    c["holder"][0] = c["api"].state.settings = saved_settings
    work = ok(await c["client"].get(url, headers=auth(FIN)))
    assert work["holder_person_id"] == EMP
    assert (await post(c, url, {"resource_version": "0" * 64}, who=FIN)).status_code == 409
    form = {"resource_version": work["resource_version"]}
    stop = ok(await post(c, url, form, who=FIN))
    stop_id = stop["request_id"]
    assert ok(await post(c, url, form, who=FIN))["request_id"] == stop_id
    await todo(c, rid, None)
    child = ok(await c["client"].get(f"/v1/approval-requests/{stop_id}", headers=auth(FIN)))
    assert (await decide(c, stop_id, child["plan_hash"], "access", FIN)).status_code == 403
    ok(await decide(c, stop_id, child["plan_hash"], "access", LEAD))
    assert await drive(c, stop_id) == "succeeded"
    assert c["store"].snapshot(c["tenant"])["seats"][seat]["active"] is False
    [review] = ok(await projection(c, rid, who=FIN))["reviews"]
    assert review["can_resolve"] and review["status"] == "manual_review_required"
    async with c["service"].connection() as conn:
        owner = await (
            await conn.execute(
                "SELECT owner_id FROM procurement_manual_reviews WHERE id=%s",
                (review["review_id"],),
            )
        ).fetchone()
    assert owner["owner_id"] == FIN
    assert review["version"] == 1 and review["cap_cents"] == 5500
    await todo(c, rid, {"pending_stops": 0, "pending_reviews": 1})
    path = f"/v1/procurement/manual-reviews/{review['review_id']}/resolve"
    body = {"expected_version": 1, "decision": "approve", "amount_cents": 4800, "reason": "checked"}
    assert (await post(c, path, {**body, "amount_cents": 5501}, who=FIN)).status_code == 409
    approved = ok(await post(c, path, body, who=FIN))
    await todo(c, rid, None)
    await settle(c, approved["execution_request_id"])
    state = c["store"].snapshot(c["tenant"])
    assert state["orders"][order]["refunded_cents"] == 4800
    assert state["orders"][order]["refunded_seat_ids"] == [seat]
    assert not state["seats"][seat]["active"]
    assert len(state["refunds"]) == 1
    async with c["service"].connection() as conn:
        submission = await (
            await conn.execute(
                "SELECT session_id FROM assistant_submissions WHERE request_id=%s", (rid,)
            )
        ).fetchone()
    sid = submission["session_id"]
    rebind = await post(
        c,
        f"/v1/assistant/conversations/{sid}/seat-rebind/preview",
        {
            "request_id": rid,
            "order_id": order,
            "seat_id": seat,
            "receiver_person_id": "employee_02",
            "reason": "Reassign",
        },
        who=BUYER,
    )
    assert rebind.status_code == 409, rebind.text
    assert rebind.json()["detail"] == "seat_aftercare_evidence_unproven"
    assert c["store"].snapshot(c["tenant"]) == state
