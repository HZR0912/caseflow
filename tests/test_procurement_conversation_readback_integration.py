"""Read back employee chat, not just a successful model run or HTTP status."""

from uuid import uuid4

import pytest

from tests.test_batch1_procurement_rules_integration import conversation, turn
from tests.test_d2_assistant_integration import BASE, ok, post
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def test_employee_can_ask_for_total_and_submission_without_editing_the_draft(procurement):
    c, who = procurement, "hr"
    sid = await conversation(c, who)
    before = c["store"].snapshot(c["tenant"])
    visible = ok(await c["client"].get("/v1/procurement/people", headers=auth(who)))
    assert {"hr", "emp"} <= {p["id"] for p in visible["items"]}, visible
    first = ok(await turn(c, sid, 0, "帮我买 2 席 ci-seat，分别给 hr 和 emp。", who))
    assert "用途" in first["procurement_reply"]
    state = first["requirement_state"]
    assert not state.get("purpose")
    assert state["assignee_ids"] == ["hr", "emp"]
    second = ok(await turn(c, sid, 1, "流水线构建", who))
    state = second["requirement_state"]
    assert state["purpose"] == "流水线构建" and state["assignee_ids"] == ["hr", "emp"]
    third = ok(await turn(c, sid, 2, "先等一下，这两个席位合计要花多少钱？", who))
    assert "110" in third["procurement_reply"] and third["requirement_state"] == state
    key = str(uuid4())
    body = {
        "content": "这张申请提交了吗？只告诉我现在的状态。",
        "expected_version": 3,
        "turn_key": key,
    }
    fourth, replay = [ok(await post(c, f"/{sid}/turns", body, who)) for _ in range(2)]
    assert "未提交" in fourth["procurement_reply"]
    assert replay["replayed"] and replay["procurement_reply"] == fourth["procurement_reply"]
    view = ok(await c["client"].get(f"{BASE}/{sid}", headers=auth(who)))
    assert view["turns"][-1]["procurement_reply"] == fourth["procurement_reply"]
    assert view["requirement_state"] == state
    assert not view["submissions"] and not view["proposals"]
    assert c["store"].snapshot(c["tenant"]) == before


async def test_semantic_read_uses_the_real_session_not_a_model_supplied_status(procurement):
    from tests.test_d3_assistant_integration import ScriptedModel, install

    c, who = procurement, "lead"
    sid = await conversation(c, who)
    ok(await turn(c, sid, 0, "帮我买 2 席 ci-seat", who))
    key = str(uuid4())
    ok(
        await post(
            c,
            f"/{sid}/turns",
            {"turn_key": key, "expected_version": 1, "content": "走到哪一关了"},
            who,
        )
    )
    model = ScriptedModel([{"procurement_read": "status"}])
    install(c, model)
    output = ok(await post(c, f"/{sid}/runs", {"turn_key": key, "expected_version": 2}, who))
    assert output["status"] == "completed" and output["usage"]["tool_calls"] == 0
    assert "未提交" in output["result"]["explanation"]["headline"]
    assert model.contexts[0]["procurement_context"]["submitted"] is False
    assert "requirement_state" not in model.contexts[0]["user"]


async def test_status_question_preserves_the_actual_confirmable_revision(procurement):
    from tests.test_d4_procurement_integration import proposal
    from tests.test_p7_procurement_integration import quote

    c = procurement
    q = ok(await quote(c, "ci-seat", 1))
    sid, plan = await proposal(
        c,
        [{"item_id": "ci-seat", "quantity": 1, "assignee_ids": ["emp"], "quote": q["quote"]}],
        5500,
    )
    status = ok(await turn(c, sid, plan["version"], "现在提交了吗？"))
    assert (
        status["current_revision"] == plan["revision"] and "未提交" in status["procurement_reply"]
    )
    actual = ok(
        await c["client"].get(f"{BASE}/{sid}/proposals/{plan['revision']}", headers=auth("emp"))
    )
    assert actual["available"] and actual["proposal_digest"] == plan["proposal_digest"]


async def test_pause_and_ask_price_keeps_lines_but_stops_purchase(procurement):
    c = procurement
    sid = await conversation(c)
    first = ok(await turn(c, sid, 0, "帮我买 2 席 ci-seat，用于构建"))
    second = ok(await turn(c, sid, 1, "先别办了，我想知道这两个席位合计要花多少钱。"))
    state = second["requirement_state"]
    assert state["intent"] == "withdrawn"
    assert state["quantity"] == first["requirement_state"]["quantity"]
    assert "110" in second["procurement_reply"] and "暂停" in second["procurement_reply"]


async def test_comparison_reference_is_read_back_without_creating_demand(procurement):
    c = procurement
    sid = await conversation(c)
    state = ok(await turn(c, sid, 0, "ci-seat 和代码托管席位哪个便宜？"))["requirement_state"]
    ambiguous = ok(await turn(c, sid, 1, "这款多少钱？"))
    assert "请明确" in ambiguous["procurement_reply"]
    chosen = ok(await turn(c, sid, 2, "ci-seat 两席多少钱？"))
    assert "110.00" in chosen["procurement_reply"]
    other = ok(await turn(c, sid, 3, "剩下那个多少钱？"))
    assert "代码托管席位" in other["procurement_reply"] and other["requirement_state"] == state


async def test_employee_is_told_when_a_recipient_is_outside_visible_directory(procurement):
    c = procurement
    sid = await conversation(c)
    first = ok(await turn(c, sid, 0, "帮我买 2 席 ci-seat，分别给 hr 和 emp。"))
    assert "匹配" in first["procurement_reply"] and "名单" in first["procurement_reply"]
    assert not first["requirement_state"].get("assignee_ids")


async def test_asking_to_add_does_not_change_order_until_employee_names_product(procurement):
    c = procurement
    sid = await conversation(c, "lead")
    original = ok(
        await turn(c, sid, 0, "帮我买 2 席 ci-seat，给 hr 和 emp，用于夜间构建。", "lead")
    )["requirement_state"]
    ask = ok(await turn(c, sid, 1, "我可以再购买一份其他商品吗？", "lead"))
    assert ask["requirement_state"] == original and "哪款商品" in ask["procurement_reply"]
    answer = ok(await turn(c, sid, 2, "design-seat", "lead"))
    lines = answer["requirement_state"]["lines"]
    assert lines[0] == original["lines"][0]
    assert (lines[1]["item_id"], lines[1]["quantity"]) == ("design-seat", 1)


async def test_employee_asking_who_can_receive_does_not_assign_anyone(procurement):
    c = procurement
    sid = await conversation(c)
    state = ok(await turn(c, sid, 0, "申请采购 2 席 ci-seat，用于研发"))["requirement_state"]
    read = ok(await turn(c, sid, 1, "我在使用人里只看到我自己的编号，怎么选到那位同事？"))
    assert "只能选你自己" in read["procurement_reply"] and read["requirement_state"] == state
