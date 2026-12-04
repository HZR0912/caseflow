"""Read-only consultation reuses the HTTP facts with a transaction-bound service."""

import pytest
from apps.api import procurement_inquiries as api
from starlette.requests import Request

from tests.test_batch1_procurement_rules_integration import conversation, turn
from tests.test_d2_assistant_integration import ok
from tests.test_p7_completion_integration import purchased_unassigned
from tests.test_procurement_inquiries_integration import closed, inquiries, opa_server, procurement

__all__ = ["closed", "inquiries", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    ("text", "state", "topic"),
    [
        ("有哪些软件可以采购？", {}, "directory_price"),
        ("ci-seat 跟 code-seat 哪个便宜？", {}, "directory_price"),
        ("整单合计多少？", {"item_id": "ci-seat", "quantity": 3}, "directory_price"),
        ("两席呢？", {"item_id": "ci-seat"}, "directory_price"),
        ("2 席", {"item_id": "ci-seat"}, "directory_price"),
        ("2 席", {"item_id": "ci-seat", "quantity_pending": True}, None),
        ("两席呢？", {"item_id": "ci-seat", "quantity_pending": True}, "directory_price"),
        ("撤回补买授权，库存还有多少？", {}, "reusable_license"),
        ("撤回申请，库存还有多少？", {}, None),
        ("ci-seat 有空席吗？", {}, "reusable_license"),
        ("库存还有多少？", {}, "reusable_license"),
        ("有哪些空闲席位？", {}, "reusable_license"),
        ("两席呢？", {}, None),
        ("请把数量改成两席", {"item_id": "ci-seat"}, None),
        ("ci-seat 多少钱，给我买两席", {}, None),
        ("ci-seat 多少钱，买两席", {}, None),
        ("审批为什么没通过", {}, None),
        ("我的预算是5000元", {}, None),
    ],
)
def test_service_can_classify_only_read_only_questions_without_io(text, state, topic):
    assert api.inquiry_topic(text, state) == topic


async def ask(c, who, text, state, *, with_context=False, **options):
    service = c["service"]
    subject = service.current_subject(who, c["tenant"])
    request = Request({"type": "http", "app": c["api"]})
    async with service.session() as (conn, _), conn.transaction():
        if with_context:
            return await api.conversation_inquiry_turn(
                request, service.on_connection(conn), subject, text, state, **options
            )
        return await api.conversation_inquiry(
            request, service.on_connection(conn), subject, text, state
        )


async def test_conversational_total_and_price_changes_quote_no_order(inquiries):
    c, calls = inquiries
    state = {"item_id": "ci-seat", "quantity": 3}
    before = c["store"].snapshot(c["tenant"])

    assert await ask(c, "emp", "请把数量改成两席", state) is None
    assert await ask(c, "intern", "整单合计多少？", state) == "当前身份没有采购查询权限。"
    assert calls == []
    total = await ask(c, "emp", "整单合计多少？", state)
    assert "3 席" in total and "165.00 CNY" in total and "不作为正式报价" in total
    single = await ask(c, "emp", "两席呢", state)
    assert "2 席" in single and "110.00 CNY" in single
    switched = await ask(c, "emp", "代码托管席位合计多少？", state)
    assert "代码托管席位" in switched and "1,200.00 CNY" in switched
    multi = await ask(c, "emp", "ci-seat 和 code-seat 各两席合计多少？", state)
    assert "2,510.00 CNY" in multi
    assert calls == [("GET", "/v1/money/catalog")] * 4
    assert state == {"item_id": "ci-seat", "quantity": 3}
    assert c["store"].snapshot(c["tenant"]) == before


async def test_recent_comparison_can_choose_then_reference_the_other_sku(inquiries):
    c, _ = inquiries

    async def ask_context(text, **options):
        return await ask(c, "emp", text, {}, with_context=True, **options)

    compare_text = "ci-seat 和代码托管席位哪个便宜？"
    _, compared = await ask_context(compare_text)
    assert compared == {
        "topic": "directory_price",
        "item_ids": ["ci-seat", "code-seat"],
        "selected_item_id": None,
    }
    ambiguous, unchanged = await ask_context("这款多少钱？", inquiry_context=compared)
    assert "请明确" in ambiguous and unchanged == compared
    chosen, focused = await ask_context("ci-seat 两席多少钱？", inquiry_context=compared)
    assert "110.00 CNY" in chosen and focused["selected_item_id"] == "ci-seat"
    other, focused = await ask_context("剩下那个多少钱？", inquiry_context=focused)
    assert "代码托管席位" in other and focused["selected_item_id"] == "code-seat"
    other, _ = await ask_context("两席呢？", previous_text="代码托管席位多少钱？")
    assert "2,400.00 CNY" in other


async def test_stock_reads_named_and_referenced_products_separately(inquiries, procurement):
    c, _ = inquiries
    await purchased_unassigned(procurement)
    _, context = await ask(c, "emp", "ci-seat 和 code-seat 哪个便宜？", {}, with_context=True)
    reply, _ = await ask(
        c, "emp", "两款分别还有库存吗？", {}, with_context=True, inquiry_context=context
    )
    assert "ci-seat：可复用 2 席" in reply and "code-seat：可复用 0 席" in reply
    reply, _ = await ask(
        c,
        "emp",
        "代码托管席位还有库存吗？",
        {"item_id": "ci-seat"},
        with_context=True,
        inquiry_context=context,
    )
    assert "code-seat" in reply and "ci-seat" not in reply


async def test_employee_can_ask_estimate_and_stock_in_one_turn(inquiries, procurement):
    c, calls = inquiries
    await purchased_unassigned(procurement)
    calls.clear()
    reply, context = await ask(
        c,
        "emp",
        "两席 ci-seat 按目录多少钱？另看一下代码托管还有可复用席位吗？",
        {},
        with_context=True,
    )
    assert "110.00 CNY" in reply and "code-seat：可复用 0 席" in reply
    assert "ci-seat：可复用" not in reply and context["selected_item_id"] == "code-seat"
    assert calls and all(method == "GET" for method, path in calls)


async def test_conversational_inventory_uses_existing_visibility(inquiries, procurement):
    c, calls = inquiries
    await purchased_unassigned(procurement)
    calls.clear()
    before = c["store"].snapshot(c["tenant"])
    text = "ci-seat 还有可复用的席位吗？"
    assert "ci-seat：可复用 2 席" in await ask(c, "emp", text, {"item_id": "code-seat"})
    assert "没有可复用席位" in await ask(c, "back_emp", text, {})
    assert "没有采购查询权限" in await ask(c, "intern", text, {})
    assert calls == []
    assert c["store"].snapshot(c["tenant"]) == before


async def test_whole_order_uses_each_state_line_without_explicit_product(inquiries):
    c, calls = inquiries
    state = {
        "item_id": "ci-seat",
        "quantity": 2,
        "lines": [{"item_id": "ci-seat", "quantity": 2}, {"item_id": "code-seat", "quantity": 3}],
    }
    reply = await ask(c, "emp", "整单合计多少？", state)
    assert "持续集成席位" in reply and "2 席估算 110.00 CNY" in reply
    assert "代码托管席位" in reply and "3 席估算 3,600.00 CNY" in reply
    assert "目录价合计 3,710.00 CNY" in reply
    explicit = await ask(c, "emp", "代码托管席位合计多少？", state)
    assert "3 席估算 3,600.00 CNY" in explicit and "持续集成席位" not in explicit
    pending = {
        **state,
        "lines": [{**state["lines"][0], "quantity_pending": True}, state["lines"][1]],
    }
    assert "请明确" in await ask(c, "emp", "整单合计多少？", pending)
    assert calls == [("GET", "/v1/money/catalog")] * 3


@pytest.mark.parametrize("revocation", ["不用补买了", "撤回补买授权"])
async def test_revoking_topup_can_also_read_inventory_in_the_same_turn(procurement, revocation):
    c = procurement
    await purchased_unassigned(c)
    sid = await conversation(c, "hr")
    first = ok(await turn(c, sid, 0, "办 3 席 ci-seat，优先复用，只补买 1 席，预算 120 元", "hr"))
    assert first["requirement_state"]["topup"] == "fixed"
    before = c["store"].snapshot(c["tenant"])
    second = ok(await turn(c, sid, 1, f"{revocation}；ci-seat 库存还有多少？", "hr"))
    assert "已撤回补买授权" in second["procurement_reply"]
    assert "ci-seat：可复用 2 席" in second["procurement_reply"]
    state = second["requirement_state"]
    assert state["topup"] == "none" and state["quantity"] == 3
    assert c["store"].snapshot(c["tenant"]) == before


POLICY_ANCHOR = "买软件正好五千元，还需要财务签字吗？"
POLICY_FOLLOWUP = "超了呢？"


async def test_legacy_policy_followup_uses_only_the_previous_same_conversation(inquiries):
    c, calls = inquiries
    sid = await conversation(c)
    first = ok(await turn(c, sid, 0, POLICY_ANCHOR))
    assert "采购金额分级" in first["procurement_reply"]
    second = ok(await turn(c, sid, 1, POLICY_FOLLOWUP))
    assert "达到或超过阈值" in second["procurement_reply"]
    assert second["requirement_state"] == first["requirement_state"]

    other_sid = await conversation(c)
    unrelated = ok(await turn(c, other_sid, 0, POLICY_FOLLOWUP))
    assert "达到或超过阈值" not in (unrelated.get("procurement_reply") or "")
    assert calls == []


async def test_policy_turn_history_is_bounded_and_gated(inquiries):
    c, calls = inquiries
    context = {"topic": "policy"}
    options = dict(with_context=True, explicit_topic="policy", inquiry_context=context)
    reply, marker = await ask(
        c, "emp", POLICY_ANCHOR, {}, with_context=True, explicit_topic="policy"
    )
    assert "采购金额分级" in reply and marker == context
    reply, _ = await ask(c, "emp", POLICY_FOLLOWUP, {}, previous_text=POLICY_ANCHOR, **options)
    assert "达到或超过阈值" in reply
    for previous in (None, POLICY_ANCHOR + "长" * 200, "采购审批制度 password=example"):
        reply, _ = await ask(c, "emp", POLICY_FOLLOWUP, {}, previous_text=previous, **options)
        assert reply == "未查到相关采购制度条款。"
    reply, _ = await ask(c, "emp", "花卉呢？", {}, previous_text=POLICY_ANCHOR, **options)
    assert reply == "未查到相关采购制度条款。"
    reply, _ = await ask(
        c,
        "emp",
        "ci-seat 多少钱？",
        {},
        with_context=True,
        inquiry_context=context,
        previous_text=POLICY_ANCHOR,
    )
    assert "55.00 CNY" in reply
    assert calls == [("GET", "/v1/money/catalog")]
    assert (
        api.inquiry_topic(
            "请把数量改成两席", {}, inquiry_context=context, previous_text=POLICY_ANCHOR
        )
        is None
    )


async def test_proposal_reads_raw_policy_question_and_excludes_same_turn_or_facts(inquiries):
    from core.assistant.procurement_conversation import process_proposal
    from core.assistant.procurement_interpreter import AskInquiryOp, TurnProposal

    c, calls = inquiries
    service = c["service"]
    subject = service.current_subject("emp", c["tenant"])
    request = Request({"type": "http", "app": c["api"]})
    anchor = AskInquiryOp(op="ask_inquiry", topic="policy", question=POLICY_ANCHOR)
    followup = AskInquiryOp(op="ask_inquiry", topic="policy", question=POLICY_FOLLOWUP)
    async with service.session() as (conn, _), conn.transaction():
        bound = service.on_connection(conn)

        async def process(text, ops, turns):
            safe = {"content": text, "facts": {}}
            state, reply, unchanged = await process_proposal(
                subject,
                {"turns": turns},
                safe,
                bound,
                TurnProposal(schema_version=2, ops=ops),
                [],
                request,
            )
            assert state == {} and unchanged
            return reply, safe

        first, saved = await process(POLICY_ANCHOR, [anchor], [])
        assert "采购金额分级" in first and saved["inquiry_context"] == {"topic": "policy"}
        # The interpreted question cannot replace the user's actual short turn.
        second, _ = await process(POLICY_FOLLOWUP, [anchor], [saved])
        assert "达到或超过阈值" in second
        no_history, _ = await process(POLICY_FOLLOWUP, [anchor], [])
        assert no_history == "未查到相关采购制度条款。"
        for excluded in (
            {"facts": {"procurement_item_id": "ci-seat"}},
            {"business_clarification": True},
        ):
            reply, _ = await process(POLICY_FOLLOWUP, [followup], [{**saved, **excluded}])
            assert reply == "未查到相关采购制度条款。"
        mixed, safe = await process(f"{POLICY_ANCHOR}；{POLICY_FOLLOWUP}", [anchor, followup], [])
        assert mixed.endswith("\n未查到相关采购制度条款。")
        assert "inquiry_context" not in safe
    assert calls == []
