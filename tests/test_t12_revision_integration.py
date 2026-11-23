from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from tests.test_d2_assistant_integration import BASE, ok, plan, post
from tests.test_d4_procurement_integration import commit, proposal
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_completion_integration import purchased_unassigned
from tests.test_p7_operations_integration import facts, replacement_body
from tests.test_p7_procurement_integration import detail, procurement, quote
from tests.test_procurement_workspace_drafts_integration import start_workspace

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def submitted_workspace(c, *, purpose=None):
    sid, path = await start_workspace(c)
    api, owner = c["client"], auth("emp")
    workspace = ok(await api.get(path, headers=owner))
    demand = {"draft": workspace["draft"], "expected_version": workspace["version"]}
    if purpose:
        demand["draft"]["purpose"] = purpose
    quote = ok(await api.post(path + "/quote", json=demand, headers=owner))
    result = ok(
        await api.post(
            path + "/submit",
            headers={**owner, "Idempotency-Key": str(uuid4())},
            json={**demand, "quote": quote["quote"], "expected_total_cents": 16500},
        )
    )
    return sid, result["request_ref"]["id"]


async def employee_turn(c, sid, content):
    async def view():
        return ok(await c["client"].get(f"{BASE}/{sid}", headers=auth("emp")))

    ok(
        await post(
            c,
            f"/{sid}/turns",
            {
                "turn_key": str(uuid4()),
                "expected_version": (await view())["version"],
                "content": content,
            },
        )
    )
    return (await view())["turns"][-1]


@pytest.mark.parametrize(
    ("receipt", "reason", "code"),
    [
        (False, "订单回执尚未核实", "procurement_order_receipt_unproven"),
        (True, "未核实的执行结果", "procurement_existing_effects_require_original_reconciliation"),
    ],
    ids=["attempt-without-key", "receipt-without-success"],
)
async def test_unproven_order_blocks_draft_and_revision(procurement, receipt, reason, code):
    c = procurement
    sid, parent = await submitted_workspace(c)
    key = str(uuid4())
    step = dict(step_id="order", operation="money.create_order", status="failed", attempts=1)
    async with c["service"].connection() as conn:
        if receipt:
            step["key"] = key
            await conn.execute(
                "INSERT INTO mockcorp_receipts(tenant,key,fingerprint,status_code,response) "
                "VALUES (%s,%s,'unconfirmed',201,'{}')",
                (c["tenant"], key),
            )
        await conn.execute(
            "INSERT INTO execution_runs(request_id,journal) VALUES (%s,%s)",
            (parent, Jsonb({"steps": [step]})),
        )
    original = await detail(c, parent)
    before = await facts(c, parent)
    rejected = await c["client"].post(
        f"/v1/procurement/requests/{parent}/revise",
        json=await replacement_body(c),
        headers={**auth("emp"), "Idempotency-Key": str(uuid4())},
    )
    assert (rejected.status_code, rejected.json()["detail"]) == (409, code)
    assert await facts(c, parent) == before
    turn = await employee_turn(c, sid, "改成 4 席")
    assert reason in turn.get("revision_blocked", ""), turn
    assert "revision_draft" not in turn
    after = await detail(c, parent)
    assert (after["plan_hash"], after["current_gate"]) == (
        original["plan_hash"],
        original["current_gate"],
    )
    assert await facts(c, parent) == before


async def test_revision_draft_masks_original_purpose(procurement):
    email = "alice@example.org"
    sid, parent = await submitted_workspace(procurement, purpose=f"联系 {email} 核对采购")
    draft = (await employee_turn(procurement, sid, "改成 4 席"))["revision_draft"]
    assert draft["parent_id"] == parent and "核对采购" in draft["purpose"]
    assert email not in draft["purpose"]


async def linked_requests(c):
    price = ok(await quote(c, "ci-seat", 1))
    line = {"item_id": "ci-seat", "quantity": 1, "assignee_ids": ["emp"], "quote": price["quote"]}
    sid, p = await proposal(c, [line], 5500)
    original = await commit(c, sid, p)
    view = ok(await c["client"].get(f"{BASE}/{sid}", headers=auth("emp")))
    successor = await plan(
        c,
        sid,
        {
            "revision_of": original["id"],
            "purpose": "设计研发工具",
            "text": "修订用途",
            "lines": [line],
            "expected_total_cents": 5500,
        },
        version=view["version"],
    )
    revised = await commit(c, sid, successor)
    return sid, original["id"], revised["id"]


async def test_ambiguous_revision_names_both_requests_without_a_draft(procurement):
    c = procurement
    sid, parent, child = await linked_requests(c)
    turn = await employee_turn(c, sid, "改成 4 席")
    reason = turn.get("revision_blocked", "")
    assert "选择" in reason and parent in reason and child in reason
    assert f"{parent} 已被 {child} 替代" in reason
    assert "revision_draft" not in turn
    items = ok(await c["client"].get("/v1/procurement/requests", headers=auth("emp")))["items"]
    assert {r["id"] for r in items} == {parent, child}


async def test_separate_demand_identifies_item_across_both_requests(procurement):
    c = procurement
    sid, parent, child = await linked_requests(c)
    turn = await employee_turn(c, sid, "另外申请 1 席")
    assert turn.get("separate_demand") == {"item_id": "ci-seat", "quantity": 1}
    assert "revision_draft" not in turn
    items = ok(await c["client"].get("/v1/procurement/requests", headers=auth("emp")))["items"]
    assert {r["id"] for r in items} == {parent, child}


async def test_reuse_only_request_identifies_item_without_a_purchase_quote(procurement):
    c = procurement
    _, order_id = await purchased_unassigned(c)
    sid, p = await proposal(
        c,
        [
            {
                "item_id": "ci-seat",
                "quantity": 1,
                "reuse_order_id": order_id,
                "assignee_ids": ["emp"],
            }
        ],
        0,
    )
    request = await commit(c, sid, p)
    assert not request["snapshot"]["procurement"]["quotes"]
    revision = await employee_turn(c, sid, "改成 2 席")
    assert revision.get("revision_draft") == {
        "parent_id": request["id"],
        "payment_proof": (await detail(c, request["id"]))["revision_scope"]["payment_proof"],
        "item_id": "ci-seat",
        "target_quantity": 2,
        "purpose": "设计研发工具",
    }
    separate = await employee_turn(c, sid, "另外申请 1 席")
    assert separate.get("separate_demand") == {"item_id": "ci-seat", "quantity": 1}
