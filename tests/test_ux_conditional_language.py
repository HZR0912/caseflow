"""Deterministic language gates for ordinary procurement turns."""

from types import SimpleNamespace

import pytest
from core.assistant.procurement_conversation import (
    blocks_append_interpretation,
    missing_fields_prompt,
    process,
    process_investigation,
    requests_draft_quote,
    requests_investigation,
)
from core.assistant.procurement_dialogue import (
    apply_procurement_turn,
    explicit_purpose,
    recipient_scope_blocked,
    uses_spoken_draft_edit,
)
from core.assistant.procurement_goal import budget_cents, requirement_update
from core.assistant.procurement_interpreter import TurnProposal

from tests.test_batch1_procurement_rules_integration import conversation, turn
from tests.test_d2_assistant_integration import ok
from tests.test_p0_p1_http_closure import closed, opa_server
from tests.test_p7_procurement_integration import procurement
from tests.test_ux_line_edit_integration import WHO, change, edit, update, view

__all__ = ["closed", "opa_server", "procurement"]

Q3 = (
    "请先查看持续集成席位（ci-seat）有多少可复用库存，只有足够3席才起草采购，"
    "预算不超过200元，用于夜间构建。"
)
NO_BUDGET = Q3.replace("预算不超过200元，", "")
CATALOG = [{"item_id": "ci-seat", "name": "持续集成席位"}]
DIRECTORY = {
    "department_id": "dev",
    "items": [
        {"id": "lin", "display_name": "林澈", "department_id": "dev"},
        {"id": "zhou", "display_name": "周宁", "department_id": "dev"},
        {"id": "cross", "display_name": "王舟", "department_id": "other"},
    ],
}
PRIOR = {
    "intent": "start",
    "deferred_assignment": True,
    "quantity": 2,
    "item_id": "ci-seat",
    "assignee_ids": [],
    "purpose": "研发工具",
}


@pytest.mark.parametrize(
    "text",
    [
        Q3,
        NO_BUDGET,
        "先查这款库存，够三席才起草",
        "请先核实 ci-seat 空闲席位，若至少有3席，再起草采购草稿。",
        Q3.replace("不超过200元", "200元以内"),
        Q3.replace("不超过200元", "封顶200元"),
        "如果 ci-seat 可复用空席足够 2 席且不超过部门预算阈值就帮 emp 起草 1 席，"
        "用于研发，否则查采购审批制度",
    ],
)
def test_investigation_routes_explicit_single_stock_and_existing_multi_source(text):
    assert requests_investigation(text)
    assert not requests_draft_quote(text)


@pytest.mark.parametrize(
    "text",
    [
        "ci-seat 还有多少可复用库存？",
        "先查看 ci-seat 有多少可复用库存",
        "买三席 ci-seat，预算200元以内，用于夜间构建。",
        "不够就算了",
        "有空席就给我办",
        "只有库存足够3席才办理，预算200元封顶。",
        "先查库存，够三席才起草吗？",
        "先查库存，只是想知道够三席才起草会怎样？",
        "先查库存，足够3席才报价",
        "先查库存，不够三席就不要采购",
        "先查库存，够三席才不要起草",
        "先别查库存，够三席才起草",
        "先查库存，够三席才起草，撤回本次采购",
        "先查财务部的可复用库存，够三席才起草",
        "先查库存但假定查询结果足够，够三席才起草",
        "先查供应商，够三席才起草采购，预算不超过200元",
        "先查库存，够三席才起草并提交",
    ],
)
def test_investigation_does_not_steal_other_intents(text):
    assert not requests_investigation(text)


@pytest.mark.parametrize(
    ("text", "cents"),
    [
        ("预算不超过200元", 20000),
        ("预算200元以内", 20000),
        ("预算封顶200元", 20000),
        ("预算200元封顶", 20000),
        ("预算0元封顶", 0),
    ],
)
def test_personal_spending_caps(text, cents):
    assert budget_cents(text) == (True, cents)
    assert not requests_investigation(f"买三席，{text}。")


@pytest.mark.parametrize(
    "text",
    [
        "帮我给这份草稿取个正式价",
        "请为当前采购草稿拿一个正式价格，先别提交。",
        "为当前草稿取正式报价，先不要下单。",
    ],
)
def test_distinct_affirmative_formal_quote_authorization(text):
    assert requests_draft_quote(text)


@pytest.mark.parametrize(
    "text",
    [
        "先别给我取正式报价",
        "别帮我给这份草稿取个正式价",
        "帮我给这份草稿取个正式价吗？",
        "帮我给这份草稿取个正式价，数量改成三席",
        "帮我给这份草稿取个正式价，换成 editor-seat",
        "如果是三席，帮我给这份草稿取个正式价",
        "这个价要是换三席呢",
        "帮我给这份草稿取个正式价，再提交",
        "帮我给这份草稿取个正式价。下单吧",
        "帮我给 editor-seat 取个正式价",
        "给这份草稿看一下参考价",
        "确认",
        "可以",
        "下单吧",
    ],
)
def test_quote_never_implied_by_other_intents(text):
    assert not requests_draft_quote(text)


def apply(text, prior=PRIOR, directory=DIRECTORY):
    return apply_procurement_turn(
        text, prior, catalog=CATALOG, directory=directory, subject_id="lead", started=True
    )


@pytest.mark.parametrize("initial", [None, "none", "required"])
def test_reuse_preference_handles_empty_modes_without_downgrading_required(initial):
    state = {**PRIOR, "reuse": initial}
    expected = "required" if initial == "required" else "preferred"
    assert requirement_update("优先复用空闲许可", state)["reuse"] == expected
    assert apply("优先复用空闲许可", state)["lines"][0]["reuse"] == expected


@pytest.mark.integration
@pytest.mark.parametrize("required", [False, True])
async def test_spoken_reuse_preference_preserves_mode_after_line_form_save(procurement, required):
    c = procurement
    sid = await conversation(c, WHO)
    text = "办一席 ci-seat，用于夜间构建"
    if required:
        text += "，只复用现有许可，不补买。"
    started = ok(await turn(c, sid, 0, text, WHO))
    [line] = started["requirement_state"]["lines"]
    saved = ok(await change(c, sid, edit(started["version"], update(line["line_id"], quantity=2))))
    [saved_line] = saved["requirement_state"]["lines"]
    assert saved_line["reuse_mode"] == ("required" if required else "none")
    assert saved_line["reuse"] == ("required" if required else None)
    assert saved_line["hard_condition"] is required

    spoken = ok(await turn(c, sid, saved["version"], "优先复用空闲许可", WHO))
    expected = "required" if required else "preferred"
    persisted = ok(await view(c, sid))
    for response in (spoken, persisted):
        [updated] = response["requirement_state"]["lines"]
        assert (updated["reuse"], updated["reuse_mode"]) == (expected, expected)
        assert updated["hard_condition"] is required
        assert updated["line_id"] == saved_line["line_id"] and updated["quantity"] == 2


@pytest.mark.parametrize("text", ["不再先买后分配", "不要再先买后分配"])
def test_explicit_negation_beats_assignment_substring(text):
    assert requirement_update(text, PRIOR)["deferred_assignment"] is False
    state = apply(text)
    assert state["deferred_assignment"] is False
    assert state["intent"] == "start"
    assert state["pending_question"] == "assignees"
    assert requirement_update("先买后分配", PRIOR)["deferred_assignment"] is True


@pytest.mark.parametrize("quantity", [2, 3])
def test_roster_answer_updates_all_named_people_but_not_quantity_or_deferred_flag(quantity):
    text = "名单定了，林澈、周宁各一席"
    assert not recipient_scope_blocked(text, DIRECTORY)
    state = apply(text, {**PRIOR, "quantity": quantity})
    assert state["assignee_ids"] == ["lin", "zhou"]
    assert state["lines"][0]["assignee_ids"] == ["lin", "zhou"]
    assert state["quantity"] == quantity
    assert state["deferred_assignment"] is True


@pytest.mark.parametrize(
    ("text", "blocked"),
    [
        ("名单定了，林澈、未知人各一席", True),
        ("名单定了，林澈、王舟各一席", True),
        ("名单定了，财务部门的林澈、周宁各一席", True),
        ("名单定了，不给林澈、周宁各一席", False),
        ("名单没定，林澈、周宁各一席", False),
        ("名单定了，周宁、周宁各一席", False),
    ],
)
def test_roster_answer_is_atomic_for_unknown_cross_department_negated_or_duplicate(text, blocked):
    assert recipient_scope_blocked(text, DIRECTORY) is blocked
    state = apply(text, {**PRIOR, "assignee_ids": ["lin"]})
    assert state["assignee_ids"] == ["lin"]
    assert state["quantity"] == 2
    assert state["pending_question"] == "assignees_unmatched"


def test_roster_answer_requires_unique_names_and_an_unambiguous_line():
    text = "名单定了，林澈、周宁各一席"
    directory = {
        **DIRECTORY,
        "items": [*DIRECTORY["items"], {**DIRECTORY["items"][0], "id": "lin2"}],
    }
    assert recipient_scope_blocked(text, directory)
    assert not apply(text, directory=directory)["assignee_ids"]
    multiple = {
        **PRIOR,
        "lines": [
            {"item_id": sku, "quantity": 2, "assignee_ids": []}
            for sku in ("ci-seat", "editor-seat")
        ],
    }
    assert apply(text, multiple) == multiple


@pytest.mark.parametrize(
    "text",
    [
        "先盘一眼 CI 并发席位的空闲许可，能凑够三个才给我草拟采购，最多花二百元，跑夜间构建用。",
        "先盘点 ci-seat 空闲许可，凑够三份再草拟采购，最多付200元。",
    ],
)
def test_spoken_stock_gate_routes(text):
    assert requests_investigation(text)
    assert budget_cents(text) == (True, 20000)
    assert not recipient_scope_blocked(text, DIRECTORY)


@pytest.mark.parametrize("verb", ["草拟", "起草"])
@pytest.mark.parametrize("suffix", ["", "采购"])
def test_draft_requester_does_not_replace_recipient_validation(verb, suffix):
    assert not recipient_scope_blocked(f"够三席才给我{verb}{suffix}", DIRECTORY)
    assert not recipient_scope_blocked(f"够三席才给林澈{verb}{suffix}", DIRECTORY)
    assert recipient_scope_blocked(f"够三席才给王舟{verb}{suffix}", DIRECTORY)


@pytest.mark.parametrize("reference", ["每人", "每个人", "各自"])
@pytest.mark.parametrize(
    ("prefix", "blocked"),
    [
        ("林澈、周宁两个人都要跑流水线，", False),
        ("", True),
        ("王五、林澈两个人都要跑流水线，", True),
        ("王舟、林澈两个人都要跑流水线，", True),
        ("王五、林澈、周宁三个人都要跑流水线，", True),
        ("林澈、林澈两个人都要跑流水线，", True),
        ("林澈、周宁三个人都要跑流水线，", True),
    ],
)
def test_distributive_reference_requires_complete_authorized_roster(prefix, blocked, reference):
    text = f"{prefix}给{reference}订一份 CI 并发许可吧。"
    assert recipient_scope_blocked(text, DIRECTORY) is blocked


@pytest.mark.asyncio
async def test_spoken_distributive_model_proposal(monkeypatch):
    from apps.api import procurement as procurement_api

    async def directory(*args, **kwargs):
        return {
            "department_id": "dev",
            "items": [
                {"id": "employee_01", "display_name": "林澈", "department_id": "dev"},
                {"id": "employee_02", "display_name": "周宁", "department_id": "dev"},
            ],
        }

    monkeypatch.setattr(procurement_api, "people", directory)
    service = SimpleNamespace(
        approvals=SimpleNamespace(on_connection=lambda conn: conn), adapters=SimpleNamespace()
    )
    proposal = TurnProposal.model_validate(
        {
            "schema_version": 2,
            "ops": [
                {
                    "op": "add_line",
                    "item_id": "ci-seat",
                    "quantity": 2,
                    "recipients": ["林澈", "周宁"],
                },
                {"op": "set_draft_meta", "purpose": "跑流水线"},
            ],
        }
    )
    state, reply, readonly = await process(
        service,
        SimpleNamespace(id="lead"),
        {"requirement_state": {}, "submissions": []},
        {"content": "林澈、周宁两个人都要跑流水线，给每人订一份 CI 并发许可吧。", "facts": {}},
        None,
        interpreted=proposal,
        catalog=CATALOG,
    )
    assert reply and not readonly
    assert state["purpose"] == "跑流水线"
    (line,) = state["lines"]
    assert (line["item_id"], line["quantity"], line["assignee_ids"]) == (
        "ci-seat",
        2,
        ["employee_01", "employee_02"],
    )


def test_spoken_deferred_purchase_fallback():
    text = "下季度跑构建，想先订两份 持续集成席位，名单我下周再给，先别分给个人。"
    state = apply(text, {})
    assert not recipient_scope_blocked(text, DIRECTORY)
    assert state["intent"] == "start"
    assert state["deferred_assignment"] is True
    assert state["item_id"] == "ci-seat" and state["quantity"] == 2
    assert state["purpose"] == "下季度跑构建"


@pytest.mark.integration
async def test_spoken_deferred_purchase_returns_reply_without_model(procurement):
    text = "下季度跑构建，想先订两份 持续集成席位，名单我下周再给，先别分给个人。"
    sid = await conversation(procurement, WHO)
    result = ok(await turn(procurement, sid, 0, text, WHO))
    state = result["requirement_state"]
    assert state["deferred_assignment"] is True
    assert (state["item_id"], state["quantity"], state["purpose"]) == ("ci-seat", 2, "下季度跑构建")
    assert result["procurement_reply"]
    updated = ok(
        await turn(
            procurement, sid, result["version"], "改一下用处，写成下季度持续集成流水线吧。", WHO
        )
    )
    assert updated["requirement_state"]["purpose"] == "下季度持续集成流水线"
    assert updated["procurement_reply"]


@pytest.mark.parametrize("verb", ["写成", "改成", "改为"])
def test_spoken_purpose_fallback(verb):
    text = f"改一下用处，{verb}下季度持续集成流水线吧。"
    assert uses_spoken_draft_edit(text) is False
    assert explicit_purpose(text) == "下季度持续集成流水线"
    assert apply(text)["purpose"] == "下季度持续集成流水线"
    assert requirement_update(text, PRIOR)["purpose"] == "下季度持续集成流水线"


@pytest.mark.asyncio
async def test_spoken_purpose_does_not_discard_interpreted_proposal(monkeypatch):
    from apps.api import procurement as procurement_api

    async def directory(*args, **kwargs):
        return DIRECTORY

    monkeypatch.setattr(procurement_api, "people", directory)
    service = SimpleNamespace(
        approvals=SimpleNamespace(on_connection=lambda conn: conn), adapters=SimpleNamespace()
    )
    text = "改一下用处，写成下季度持续集成流水线吧。"
    proposal = TurnProposal.model_validate(
        {"schema_version": 2, "ops": [{"op": "set_draft_meta", "purpose": "模型新用途"}]}
    )
    state, reply, readonly = await process(
        service,
        SimpleNamespace(id="lead"),
        {"requirement_state": PRIOR, "submissions": []},
        {"content": text, "facts": {}},
        None,
        interpreted=proposal,
        catalog=CATALOG,
    )
    assert state["purpose"] == "模型新用途"
    assert reply and not readonly


@pytest.mark.parametrize("text", ["把用途换成夜间构建", "请将用途换为用于夜间构建。"])
def test_explicit_purpose_replacement_is_not_a_line_edit(text):
    assert explicit_purpose(text) == "夜间构建"
    assert requirement_update(text, PRIOR)["purpose"] == "夜间构建"
    state = apply(text)
    assert state["purpose"] == "夜间构建"
    assert state["quantity"] == 2
    assert state["item_id"] == "ci-seat"
    assert state["deferred_assignment"] is True


@pytest.mark.parametrize(
    "text", ["不要把用途换成夜间构建", "把用途换成夜间构建吗？", "把用途换成待定"]
)
def test_nonassertive_purpose_replacement_retains_prior_value(text):
    assert explicit_purpose(text) is None
    assert requirement_update(text, PRIOR)["purpose"] == PRIOR["purpose"]
    assert apply(text)["purpose"] == PRIOR["purpose"]


def test_missing_fields_and_ready_guidance_remain_in_the_assistant():
    assert "采购用途" in missing_fields_prompt({})
    assert "工作台" not in missing_fields_prompt({}) + missing_fields_prompt(PRIOR)
    assert "只取价，不提交" in missing_fields_prompt(PRIOR)
    assert "取得报价并预演" in missing_fields_prompt(PRIOR)


@pytest.mark.asyncio
async def test_missing_investigation_model_or_evidence_cannot_mutate_draft():
    unverified = SimpleNamespace(
        proposal=TurnProposal.model_validate(
            {"schema_version": 2, "ops": [{"op": "clarify_needed"}]}
        ),
        reply=None,
        guardrail_violations=["investigation_unavailable"],
        condition_trace=[],
        evidence_refs=[],
        budget_exhausted=False,
        budget_reason=None,
    )
    safe = {"content": Q3}
    state, reply, readonly = await process_investigation(
        None, {"requirement_state": PRIOR}, safe, None, unverified
    )
    assert state == PRIOR
    assert readonly
    assert "无法核实" in reply and "未起草" in reply
    assert not safe["investigation"]["evidence_refs"]
    assert not safe.get("requested_draft_quote")


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["确认", "可以", "下单吧"])
async def test_pure_affirmation_turn_cannot_request_quote_or_submit(text):
    service = SimpleNamespace(
        approvals=SimpleNamespace(on_connection=lambda conn: conn), adapters=SimpleNamespace()
    )
    safe = {"content": text, "facts": {}}
    state, reply, readonly = await process(
        service, None, {"requirement_state": PRIOR, "submissions": []}, safe, None
    )
    assert state == PRIOR
    assert readonly
    assert "不会自动取报价或提交" in reply
    assert set(safe) == {"content", "facts"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "这个价要是换三席呢",
        "如果改成三席呢",
        "要是换三席多少钱",
        "如果把商品换成 editor-seat 呢？",
        "假如把名单换成周宁呢？",
    ],
)
async def test_hypothetical_edit_is_read_only_even_with_interpreted_write(text):
    prior = {**PRIOR, "assignee_ids": ["lin", "zhou"]}
    assert requirement_update(text, prior, started=True) == prior
    assert apply(text, prior) == prior
    assert blocks_append_interpretation(text, {})
    assert not requests_draft_quote(text)
    service = SimpleNamespace(
        approvals=SimpleNamespace(on_connection=lambda conn: conn), adapters=SimpleNamespace()
    )
    proposed_write = TurnProposal.model_validate(
        {"schema_version": 2, "ops": [{"op": "update_line", "target_line_id": "L1", "quantity": 3}]}
    )
    safe = {"content": text, "facts": {}}
    state, reply, readonly = await process(
        service,
        None,
        {"requirement_state": prior, "submissions": []},
        safe,
        None,
        interpreted=proposed_write,
    )
    assert readonly and state == prior
    assert "要修改当前草稿吗" in reply and "未取报价" in reply
    assert set(safe) == {"content", "facts"}


@pytest.mark.parametrize("text", ["改成 3 席", "把数量换成 3 席"])
def test_unconditional_quantity_command_still_modifies_quantity(text):
    assert not blocks_append_interpretation(text, {})
    assert apply(text)["quantity"] == 3


@pytest.mark.parametrize(
    "text", [NO_BUDGET, "如果 ci-seat 可复用空席足够3席且低于预算阈值就起草采购"]
)
def test_explicit_conditional_draft_still_routes_to_investigation(text):
    assert requests_investigation(text)
    assert not blocks_append_interpretation(text, {})
