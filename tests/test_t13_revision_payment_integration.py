import json
from uuid import uuid4

import pytest

from tests.test_d4_procurement_integration import commit, proposal, send
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_completion_integration import post, purchased_unassigned
from tests.test_p7_operations_integration import facts
from tests.test_p7_procurement_integration import decide, detail, drive, procurement, quote, submit
from tests.test_t12_revision_integration import employee_turn, submitted_workspace

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def test_assistant_turn_round_trips_revision_payment_proof(procurement):
    c = procurement
    sid, parent = await submitted_workspace(c)
    draft = (await employee_turn(c, sid, "改成 4 席"))["revision_draft"]
    path = f"/v1/assistant/conversations/{sid}"
    view = (await c["client"].get(path, headers=auth("emp"))).json()
    saved = {
        "revision_of": parent,
        "purpose": draft["purpose"],
        "payment_proof": draft["payment_proof"],
        "lines": [{"item_id": "ci-seat", "quantity": 4, "assignee_ids": [], "reuse": False}],
    }
    response = await send(
        c,
        f"/{sid}/turns",
        {
            "turn_key": str(uuid4()),
            "expected_version": view["version"],
            "content": "已明确采购使用人、商品与数量，准备新方案",
            "facts": {"procurement_draft": json.dumps(saved, ensure_ascii=False)},
        },
    )
    assert response.is_success, response.text
    current = (await c["client"].get(path, headers=auth("emp"))).json()
    assert current["requirement_state"]["draft"]["payment_proof"] == draft["payment_proof"]
    assert json.loads(current["turns"][-1]["facts"]["procurement_draft"]) == saved


async def test_reviewed_payment_proof_changes_only_after_payment(procurement):
    c = procurement
    _, parent = await submitted_workspace(c)
    original = await detail(c, parent)
    unpaid = original.get("revision_scope", {}).get("payment_proof")
    assert unpaid, "unpaid original has no reviewable payment proof"
    assert (await decide(c, parent, original["plan_hash"], "procurement", "lead")).is_success
    assert await drive(c, parent) == "blocked"
    paid = (await detail(c, parent))["revision_scope"]
    assert paid["paid_cents"] == 16500 and paid["payment_proof"] != unpaid
    assert (await detail(c, parent))["revision_scope"]["payment_proof"] == paid["payment_proof"]


async def test_reconfirmation_binds_whole_original_payment(procurement):
    c = procurement
    _, parent = await submitted_workspace(c)
    original = await detail(c, parent)
    quote_response = await quote(c, "sandbox-seat", 1)
    q = quote_response.json()
    body = {
        "text": "修订",
        "purpose": "保留原采购并核对新增工具",
        "expected_total_cents": q["total_cents"],
        "lines": [{"item_id": "sandbox-seat", "quantity": 1, "quote": q["quote"]}],
        "payment_proof": original["revision_scope"]["payment_proof"],
    }
    assert (await decide(c, parent, original["plan_hash"], "procurement", "lead")).is_success
    assert await drive(c, parent) == "blocked"
    before = await facts(c, parent)
    path = f"/v1/procurement/requests/{parent}/revise"
    stale = await post(c, path, body)
    assert (stale.status_code, stale.json()["detail"]) == (409, "procurement_payment_changed")
    assert await facts(c, parent) == before
    paid = (await detail(c, parent))["revision_scope"]
    result = await post(c, path, {**body, "payment_proof": paid["payment_proof"]})
    assert result.is_success, result.text
    items = (await c["client"].get("/v1/procurement/requests", headers=auth("emp"))).json()["items"]
    context = next(row["summary"] for row in items if row["id"] == result.json()["id"])
    assert context["paid_cents"] == 16500
    assert context["remaining_payable_cents"] == q["total_cents"]
    assert context["approval_total_cents"] == 16500 + q["total_cents"]


async def test_split_lines_cannot_exceed_paid_capacity(procurement):
    c = procurement
    original, order = await purchased_unassigned(c)
    parent = original["id"]
    before = await facts(c, parent)
    line = {"item_id": "ci-seat", "quantity": 2, "reuse_order_id": order}
    response = await post(
        c,
        f"/v1/procurement/requests/{parent}/revise",
        {
            "text": "修订",
            "purpose": "复用已付许可",
            "expected_total_cents": 0,
            "lines": [line, line],
        },
    )
    assert (response.status_code, response.json()["detail"]) == (
        409,
        "procurement_revision_target_exceeds_paid_license",
    )
    assert await facts(c, parent) == before


async def test_assistant_cannot_confirm_pre_payment_revision(procurement):
    c = procurement
    _, parent = await submitted_workspace(c)
    original = await detail(c, parent)
    q = (await quote(c, "ci-seat", 4)).json()
    sid, plan = await proposal(
        c,
        [{"item_id": "ci-seat", "quantity": 4, "quote": q["quote"]}],
        q["total_cents"],
        revision_of=parent,
        payment_proof=original["revision_scope"]["payment_proof"],
    )
    assert (await decide(c, parent, original["plan_hash"], "procurement", "lead")).is_success
    assert await drive(c, parent) == "blocked"
    before = await facts(c, parent)
    rejected = await send(
        c,
        f"/{sid}/confirmations",
        {
            "confirmation_key": str(uuid4()),
            "expected_version": plan["version"],
            "revision": plan["revision"],
            "proposal_digest": plan["proposal_digest"],
        },
    )
    assert rejected.status_code == 409
    assert rejected.json()["detail"] == "procurement_revision_target_exceeds_paid_license"
    assert await facts(c, parent) == before


async def test_legacy_review_counts_each_reused_order_for_same_item(procurement):
    c = procurement
    _, first = await purchased_unassigned(c)
    q = (await quote(c, "ci-seat", 2)).json()
    second_request = await post(
        c,
        "/v1/procurement/requests",
        {
            "text": "采购",
            "purpose": "另行采购测试库存",
            "expected_total_cents": q["total_cents"],
            "exception_reason": "为不同项目保留两份独立许可库存",
            "lines": [{"item_id": "ci-seat", "quantity": 2, "quote": q["quote"]}],
        },
    )
    assert second_request.is_success, second_request.text
    row = second_request.json()
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).is_success
    await drive(c, row["id"])
    second = (await detail(c, row["id"]))["procurement_result"]["orders"][0]
    sid, plan = await proposal(
        c,
        [
            {
                "item_id": "ci-seat",
                "quantity": 2,
                "assignee_ids": ["emp", "peer"],
                "reuse_allocations": [
                    {"order_id": first, "assignee_ids": ["emp"]},
                    {"order_id": second, "assignee_ids": ["peer"]},
                ],
            }
        ],
        0,
        "hr",
    )
    original = await commit(c, sid, plan, "hr")
    reused = original["snapshot"]["procurement"]["reused_licenses"]
    assert {r["order_id"] for r in reused} == {first, second}
    parent = original["id"]
    before = await facts(c, parent)
    response = await c["client"].post(
        f"/v1/procurement/requests/{parent}/revise",
        headers={**auth("hr"), "Idempotency-Key": str(uuid4())},
        json={
            "text": "修订",
            "purpose": "复用原许可",
            "expected_total_cents": 0,
            "lines": [
                {
                    "item_id": "ci-seat",
                    "quantity": 1,
                    "assignee_ids": ["emp"],
                    "reuse_order_id": reused[-1]["order_id"],
                }
            ],
        },
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "procurement_payment_changed"
    assert await facts(c, parent) == before


async def test_legacy_review_needs_all_paid_orders(procurement):
    c = procurement
    original, order = await purchased_unassigned(c)
    parent = original["id"]
    q = (await quote(c, "sandbox-seat", 1)).json()
    body = {
        "text": "修订",
        "purpose": "核对新增工具",
        "expected_total_cents": q["total_cents"],
        "lines": [{"item_id": "sandbox-seat", "quantity": 1, "quote": q["quote"]}],
    }
    path = f"/v1/procurement/requests/{parent}/revise"
    before = await facts(c, parent)
    missing = await post(c, path, body)
    assert missing.status_code == 409, missing.status_code
    assert missing.json()["detail"] == "procurement_payment_changed"
    assert await facts(c, parent) == before
    body["lines"].append(
        {"item_id": "ci-seat", "quantity": 1, "assignee_ids": ["emp"], "reuse_order_id": order}
    )
    accepted = await post(c, path, body)
    assert accepted.is_success, accepted.text


async def test_partial_reference_requires_review_of_both_payments(procurement):
    c = procurement
    parent = (await submit(c, [("ci-seat", 1), ("sandbox-seat", 2)], expected=1005300)).json()
    rid = parent["id"]
    for gate, actor in (("procurement", "lead"), ("finance", "finance")):
        assert (await decide(c, rid, parent["plan_hash"], gate, actor)).is_success
        await drive(c, rid)
    scope = (await detail(c, rid))["revision_scope"]
    assert len(scope["orders"]) == 2 and scope["paid_cents"] == 1005300
    order = next(o for o in scope["orders"] if o["item_id"] == "sandbox-seat")
    path = f"/v1/procurement/requests/{rid}/revise"
    body = {
        "text": "修订",
        "purpose": "分配已付许可",
        "expected_total_cents": 0,
        "lines": [
            {
                "item_id": "sandbox-seat",
                "quantity": 1,
                "assignee_ids": ["emp"],
                "reuse_order_id": order["order_id"],
            }
        ],
    }
    before = await facts(c, rid)
    rejected = await post(c, path, body)
    assert (rejected.status_code, rejected.json()["detail"]) == (409, "procurement_payment_changed")
    assert await facts(c, rid) == before
    accepted = await post(c, path, {**body, "payment_proof": scope["payment_proof"]})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["snapshot"]["procurement"]["source_revision"]["paid_cents"] == 1005300


async def test_payment_while_reviewing_four_seats(procurement):
    c = procurement
    sid, parent = await submitted_workspace(c)
    draft = (await employee_turn(c, sid, "改成 4 席"))["revision_draft"]
    assert (
        draft.get("payment_proof") == (await detail(c, parent))["revision_scope"]["payment_proof"]
    )
    q = (await quote(c, draft["item_id"], draft["target_quantity"])).json()
    body = {
        "text": "确认修订",
        "purpose": draft["purpose"],
        "expected_total_cents": 22000,
        "lines": [{"item_id": draft["item_id"], "quantity": 4, "quote": q["quote"]}],
    }
    original = await detail(c, parent)
    assert (await decide(c, parent, original["plan_hash"], "procurement", "lead")).is_success
    assert await drive(c, parent) == "blocked"
    paid = await detail(c, parent)
    assert paid["procurement_result"]["status"] == "purchased_unassigned"
    before = await facts(c, parent)
    rejected = await post(c, f"/v1/procurement/requests/{parent}/revise", body)
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["detail"] == "procurement_revision_target_exceeds_paid_license"
    assert await facts(c, parent) == before
    review = await employee_turn(c, sid, "改成 4 席")
    assert "4 席" in review.get("revision_blocked", ""), review
    assert "已付" in review["revision_blocked"]
    assert "revision_draft" not in review
    assert await facts(c, parent) == before


async def test_inherited_and_current_product_require_clarification(procurement):
    c = procurement
    original, _ = await purchased_unassigned(c)
    paid = (await detail(c, original["id"]))["revision_scope"]
    q = (await quote(c, "sandbox-seat", 1)).json()
    sid, plan = await proposal(
        c,
        [{"item_id": "sandbox-seat", "quantity": 1, "assignee_ids": ["emp"], "quote": q["quote"]}],
        q["total_cents"],
        revision_of=original["id"],
        payment_proof=paid["payment_proof"],
    )
    parent = (await commit(c, sid, plan))["id"]
    before = await facts(c, parent)
    active = await detail(c, parent)
    assert active["status"] == "awaiting_approval"
    assert active["revision_scope"].get("paid_cents") == paid["paid_cents"]
    turn = await employee_turn(c, sid, "改成 4 席")
    assert "明确要修订的商品" in turn.get("revision_blocked", ""), turn
    assert "revision_draft" not in turn and await facts(c, parent) == before


async def test_missing_reused_order_blocks_both_entries_even_for_other_item(procurement):
    c = procurement
    _, order = await purchased_unassigned(c)
    sid, plan = await proposal(
        c,
        [{"item_id": "ci-seat", "quantity": 1, "reuse_order_id": order, "assignee_ids": ["emp"]}],
        0,
    )
    parent = (await commit(c, sid, plan))["id"]
    proof = (await detail(c, parent))["revision_scope"]["payment_proof"]
    q = (await quote(c, "sandbox-seat", 1)).json()
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE mockcorp_state SET state=state #- ARRAY['orders', %s] WHERE tenant=%s",
            (order, c["tenant"]),
        )
    before = await facts(c, parent)
    turn = await employee_turn(c, sid, "改成 2 席")
    assert "已付款效果发生变化" in turn.get("revision_blocked", "")
    assert await facts(c, parent) == before
    response = await post(
        c,
        f"/v1/procurement/requests/{parent}/revise",
        {
            "text": "修订",
            "purpose": "另一个商品",
            "payment_proof": proof,
            "expected_total_cents": q["total_cents"],
            "lines": [{"item_id": "sandbox-seat", "quantity": 1, "quote": q["quote"]}],
        },
    )
    assert (response.status_code, response.json().get("detail")) == (
        409,
        "procurement_retained_effect_changed",
    )
    assert await facts(c, parent) == before


async def test_reuse_only_license_limits_revision_in_both_entries(procurement):
    c = procurement
    _, order = await purchased_unassigned(c)
    line = {"item_id": "ci-seat", "quantity": 1, "reuse_order_id": order, "assignee_ids": ["emp"]}
    sid, plan = await proposal(c, [line], 0)
    parent = (await commit(c, sid, plan))["id"]
    before = await facts(c, parent)
    turn = await employee_turn(c, sid, "改成 4 席")
    assert "超过" in turn.get("revision_blocked", ""), turn
    assert await facts(c, parent) == before
    response = await post(
        c,
        f"/v1/procurement/requests/{parent}/revise",
        {
            "purpose": "复用原许可",
            "text": "修订",
            "expected_total_cents": 0,
            "lines": [{**line, "quantity": 4}],
        },
    )
    assert (response.status_code, response.json()["detail"]) == (
        409,
        "procurement_revision_target_exceeds_paid_license",
    )
    assert await facts(c, parent) == before
