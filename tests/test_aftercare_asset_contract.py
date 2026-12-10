"""Exercise the internal single-seat contract against real OPA, PostgreSQL and MCP."""

from uuid import uuid4

import pytest
from core.assets.contracts import InventoryRequest
from core.assets.service import InventoryService
from core.assets.workflow import prepare_seat_rebind
from core.tools.grant import CallAuthorizer
from core.tools.mcp_gateway import McpToolGateway
from core.tools.preview_auth import digest

from tests.test_aftercare_rebind_intake import aftercare  # noqa: F401
from tests.test_mcp_asset_versions_integration import external_edit
from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401
from tests.test_p7_procurement_integration import decide, drive, procurement, submit  # noqa: F401

pytestmark = pytest.mark.integration


async def paid_seat(c):
    opened = await submit(c, [("ci-seat", 1)], expected=5500, assignee_ids=["emp"])
    assert opened.is_success, opened.text
    root = opened.json()
    approved = await decide(c, root["id"], root["plan_hash"], "procurement", "lead")
    assert approved.is_success, approved.text
    assert await drive(c, root["id"]) == "succeeded"
    state = c["store"].snapshot(c["tenant"])
    [seat] = state["seats"].values()
    [order] = state["orders"].values()
    return root, seat, order


async def open_case(c, root, seat, order):
    from core.procurement.seat_aftercare import _finish, _seal_selection

    service = c["service"]
    handler = service.current_subject("finance", c["tenant"])
    requester = c["subjects"]["emp"]
    inv = InventoryService(
        service, "isolated-grant-secret", "http://provider", client=c["provider"]
    )
    snapshot = await inv.create(handler, InventoryRequest(person_id="emp"), "Bearer finance")
    assert snapshot.systems["money"].complete, snapshot.model_dump()
    [resource] = [
        r for r in snapshot.systems["money"].items if r.id == "user_binding:" + seat["id"]
    ]
    cid = str(uuid4())
    async with service.session() as (conn, _), conn.transaction():
        journal = (
            await (
                await conn.execute(
                    "SELECT journal FROM execution_runs WHERE request_id=%s", (root["id"],)
                )
            ).fetchone()
        )["journal"]
        receipt_keys = {e["operation"]: e["key"] for e in journal["steps"]}
        selection = dict(
            request_id=root["id"],
            requester=requester.id,
            order_id=order["id"],
            seat_id=seat["id"],
            item_id=seat["item"],
            department_id="front",
            holder_person_id="emp",
            receiver_person_id="peer",
            reason="Wrong original assignment",
            resource_version=resource.version,
            source_plan_hash=root["plan_hash"],
            payment_receipt_key=receipt_keys["money.create_order"],
            delivery_receipt_key=receipt_keys["money.bind_seat"],
            delivery_request_id=root["id"],
        )
        bound = service.on_connection(conn)
        prepared = await prepare_seat_rebind(
            bound, inv, handler, case_id=cid, snapshot_id=snapshot.id, selection=selection
        )
        await conn.execute(
            "INSERT INTO procurement_seat_rebind_cases(id,tenant,source_request_id,order_id,"
            "seat_id,requester,business_key,input_hash,sealed_selection,status) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'pending_asset_review')",
            (
                cid,
                c["tenant"],
                root["id"],
                order["id"],
                seat["id"],
                requester.id,
                uuid4(),
                digest(selection),
                _seal_selection(service, requester, cid, selection),
            ),
        )
        case = await _finish(conn, bound, handler, cid, prepared)
        row = await service.row(conn, case["asset_request_id"], handler)
    step = prepared.plan.steps[0]
    assert step.arguments["expected_version"] == resource.version
    assert len(step.arguments["expected_version"]) == len(step.arguments["receiver_version"]) == 64
    return row, step


def ledger(c):
    with c["store"]._connect() as conn:
        return conn.execute(
            "SELECT * FROM mockcorp_ledger WHERE tenant=%s ORDER BY id", (c["tenant"],)
        ).fetchall()


@pytest.mark.parametrize("change", [None, "version", "refund", "duplicate"])
async def test_single_seat_contract(aftercare, change):  # noqa: F811
    c = aftercare
    root, seat, order = await paid_seat(c)
    row, step = await open_case(c, root, seat, order)
    args = step.arguments
    body = {"actions": [{"operation": step.operation, "arguments": args}]}
    normal = await c["client"].post(
        "/v1/assets/operations/preview", json=body, headers=auth("finance")
    )
    assert normal.status_code == 422, normal.text
    async with c["service"].connection() as conn:
        [gate] = await (
            await conn.execute(
                "SELECT contract FROM approval_gates WHERE request_id=%s", (row["id"],)
            )
        ).fetchall()
    contract = gate["contract"]
    assert contract["gate_id"] == "access" and contract["required_capabilities"] == [
        "finance.approve"
    ]
    assert contract["resource_bindings"][step.id]["expected_version"] == args["expected_version"]
    assert contract["quote_bindings"] == {}
    for who, status in (("emp", 404), ("finance", 403), ("security", 403)):
        result = await decide(c, row["id"], row["plan_hash"], "access", who)
        assert result.status_code == status, (who, result.text)
    if change == "version":
        external_edit(c, "seats", seat["id"], {**seat, "active": False})
    elif change == "refund":
        external_edit(c, "orders", order["id"], {**order, "refunded_cents": 5500})
    if change in {"version", "refund"}:
        result = await decide(c, row["id"], row["plan_hash"], "access", "plain_finance")
        assert result.status_code == 409, result.text
        return
    approved = await decide(c, row["id"], row["plan_hash"], "access", "plain_finance")
    assert approved.is_success, approved.text
    receiver = args["receiver_account_id"]  # fixture uses the identity ID as account ID
    if change == "duplicate":
        external_edit(
            c, "seats", "conflicting-seat", {**seat, "id": "conflicting-seat", "user_id": receiver}
        )
    before = c["store"].snapshot(c["tenant"])
    entries = ledger(c)
    c["jobs"].gateway_factory = lambda settings, _: McpToolGateway(
        settings, "Bearer service", authorizer=CallAuthorizer("isolated-grant-secret")
    )
    assert await drive(c, row["id"]) == ("blocked" if change else "succeeded")
    after = c["store"].snapshot(c["tenant"])
    assert after["orders"] == before["orders"] and after["balance_cents"] == before["balance_cents"]
    assert ledger(c) == entries
    assert after["seats"] == (
        before["seats"] if change else {seat["id"]: {**seat, "user_id": receiver}}
    )
    with c["store"]._connect() as conn:
        receipts = conn.execute(
            "SELECT e.operation,e.changes,r.response FROM mockcorp_asset_effects e "
            "JOIN mockcorp_receipts r ON r.tenant=e.tenant AND r.key=e.receipt_key "
            "WHERE e.tenant=%s AND e.request_id=%s",
            (c["tenant"], row["id"]),
        ).fetchall()
    if change:
        assert receipts == []
    else:
        [(operation, [effect], result)] = receipts
        assert operation == "money.rebind_seat" and result["dry_run"] is False
        assert result["result"]["id"] == seat["id"]
        assert effect["before"] == seat and effect["after"] == after["seats"][seat["id"]]
