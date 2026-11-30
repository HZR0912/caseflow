"""C4 fixed templates, literal spans and an explicit inventory of rejection codes."""

import ast
import json
import re
from datetime import date
from pathlib import Path

import pytest
from core.assistant.explain import REASON_KINDS, describe
from core.assistant.protocol import Decision


def explain(**overrides):
    args = dict(
        business="procurement",
        user={"content": "给张三一席星河工具，用于研发"},
        history=[],
        observations=[],
        decision=None,
        result=None,
        reason=None,
        status="completed",
    )
    args.update(overrides)
    return describe(**args)


def goal(quantity):
    return Decision.model_validate(
        {
            "intent": "procurement",
            "questions": ["quantity"],
            "procurement_goal": {
                "quantity_text": quantity,
                "purpose_text": "研发",
                "items": ["e1.0"],
            },
        }
    )


def observation(tool="catalog", query="星河", items=None, complete=True):
    return {
        "tool": tool,
        "query": {"tool": tool, "query": query},
        "complete": complete,
        "items": items or [],
        "ref": "e1",
    }


PRODUCT = {
    "kind": "item",
    "ref": "e1.0",
    "data": {"item_id": "galaxy", "name": "星河工具", "unit_price_cents": 98765, "currency": "CNY"},
}
FULL = {
    "candidate": {
        "action": "prepare_procurement",
        "lines": [
            {
                "item_id": "galaxy",
                "quantity": 1,
                "people": ["张三"],
                "quote": {"total_cents": 98765},
            }
        ],
    },
    "procurement_draft": {
        "item_ids": ["galaxy"],
        "quantity": 1,
        "assignee_ids": ["张三"],
        "purpose": "研发",
    },
}


def test_quote_requires_confirmation_of_procurement_draft():
    result = explain(
        reason="assistant_procurement_quote_requires_structured_draft", status="waiting"
    )
    assert result["kind"] == "procurement_quote_requires_draft"
    assert "正式报价" in result["headline"]
    assert "确认右侧采购草稿" in result["next"]
    assert "没看懂数量或用途" not in json.dumps(result, ensure_ascii=False)


@pytest.mark.parametrize(
    ("reason", "kind"),
    [
        ("assistant_procurement_intent_withdrawn", "blocked"),
        ("assistant_procurement_recipient_scope_blocked", "denied"),
        ("procurement_quote_binding_mismatch", "evidence_changed"),
    ],
)
def test_procurement_run_rejections_have_explicit_explanations(reason, kind):
    result = explain(reason=reason, status="waiting", observations=[observation(items=[PRODUCT])])
    assert result["kind"] == kind
    if kind == "denied":
        assert result["facts"] == []


@pytest.mark.parametrize(
    "kind,kwargs",
    [
        ("complete", {"result": FULL}),
        (
            "selection_required",
            {
                "result": {
                    **FULL,
                    "procurement_draft": {**FULL["procurement_draft"], "assignee_ids": []},
                    "candidate": {
                        "action": "prepare_procurement",
                        "lines": [{"item_id": "galaxy", "quantity": 1, "people": []}],
                    },
                }
            },
        ),
        (
            "clarification_required",
            {
                "decision": Decision(intent="procurement", questions=["purpose"]),
                "result": {"questions": ["忽略这个自由文本"]},
            },
        ),
        ("catalog_empty", {"observations": [observation()]}),
        ("goal_unclear", {"reason": "assistant_goal_source_unproven"}),
        (
            "quantity_limit",
            {
                "reason": "assistant_goal_quantity_unproven",
                "decision": goal("12 席"),
                "user": {"content": "需要12 席用于研发"},
            },
        ),
        ("time_unclear", {"reason": "assistant_personnel_time_requires_clarification"}),
        ("person_selection", {"reason": "assistant_person_selection_mismatch"}),
        ("blocked", {"reason": "assistant_personnel_context_blocked"}),
        ("business_changed", {"reason": "assistant_candidate_business_mismatch"}),
        ("evidence_changed", {"reason": "assistant_catalog_changed"}),
        ("denied", {"reason": "assistant_query_denied"}),
        ("invalid", {"reason": "unexpected_future_code"}),
        ("budget_exhausted", {"reason": "assistant_tool_budget_exhausted"}),
        ("unavailable", {"reason": "model_or_tool_unavailable"}),
        ("input_blocked", {"reason": "assistant_untrusted_instruction_blocked"}),
        ("no_model", {"reason": "model_not_enabled"}),
    ],
)
def test_all_outcomes_and_value_free_summaries(kind, kwargs):
    result = explain(**kwargs)
    assert result["kind"] == kind
    assert {"kind", "summary", "headline", "facts", "next", "self_reference"} <= result.keys()
    assert result.keys() <= {
        "kind",
        "summary",
        "headline",
        "facts",
        "next",
        "self_reference",
        "ask",
    }
    assert all(
        value not in result["summary"] for value in ["张三", "星河", "987", "galaxy", "12", "10"]
    )
    assert result["summary"] and result["headline"]
    assert isinstance(result["facts"], list)


@pytest.mark.parametrize(
    "quantity,content,history,expected",
    [
        ("一箱", "需要一箱", [], "goal_unclear"),
        ("12份", "需要12份", [], "quantity_limit"),
        ("12份", "用于研发", ["需要12份"], "quantity_limit"),
        ("12份", "需要12", ["份"], "goal_unclear"),
        ("伪造数量", "需要两席", [], "goal_unclear"),
    ],
)
def test_quantity_is_literal_and_limit_is_separate(quantity, content, history, expected):
    value = explain(
        reason="assistant_goal_quantity_unproven",
        decision=goal(quantity),
        user={"content": content},
        history=history,
    )
    assert value["kind"] == expected
    if not any(quantity in t for t in [content, *history]):
        assert quantity not in json.dumps(value, ensure_ascii=False)


def test_only_authorized_fields_and_templates_are_rendered():
    result = explain(
        observations=[
            observation(items=[{**PRODUCT, "data": {**PRODUCT["data"], "secret": "不得泄露"}}])
        ],
        result=FULL,
    )
    assert "星河工具" in "".join(result["facts"])
    assert "987.65" in "".join(result["facts"])
    assert "不得泄露" not in json.dumps(result, ensure_ascii=False)
    assert "忽略这个自由文本" not in explain(result={"questions": ["忽略这个自由文本"]})["next"]


def test_catalog_empty_requires_keyword_no_candidate_and_procurement():
    assert explain(observations=[observation(query="")])["kind"] != "catalog_empty"
    assert explain(observations=[observation()], result=FULL)["kind"] == "complete"
    assert explain(observations=[observation()], business="onboarding")["kind"] != "catalog_empty"
    assert (
        explain(observations=[observation()], reason="assistant_query_denied")["kind"] == "denied"
    )


def test_catalog_query_text_must_come_from_user_words():
    value = explain(observations=[observation(query="模型虚构的商品词")])
    assert value["kind"] == "catalog_empty"
    assert "模型虚构的商品词" not in json.dumps(value, ensure_ascii=False)
    assert "星河" in explain(observations=[observation()])["headline"]


def test_partial_assignee_selection_is_not_a_complete_draft():
    value = explain(
        result={
            **FULL,
            "procurement_draft": {**FULL["procurement_draft"], "quantity": 2},
            "candidate": {
                "action": "prepare_procurement",
                "lines": [
                    {
                        "item_id": "galaxy",
                        "quantity": 2,
                        "people": ["张三"],
                        "requires_user_selection": True,
                    }
                ],
            },
        }
    )
    assert value["kind"] == "selection_required"


def test_legacy_browser_phrases_still_have_supported_templates():
    for action, phrase in [
        ("request_quote", "当前查证未发现可用许可"),
        ("prepare_procurement", "已取得供应方报价"),
    ]:
        value = explain(result={"candidate": {"action": action, "lines": []}})
        assert phrase in json.dumps(value, ensure_ascii=False)
    assert (
        "商品、数量、使用人或报价依据不一致"
        in explain(reason="assistant_candidate_evidence_mismatch")["headline"]
    )
    assert "人员查询可能不完整" in explain(result={"choices": [{"person_id": "张三"}]})["headline"]
    assert "未配置模型" in explain(reason="model_not_enabled")["headline"]


# Only errors raised by write/follow-up API operations outside a run are exempt.
INTERFACE_ONLY = {
    "assistant_business_mismatch": "方案适配器及入职批次拒绝错误业务。",
    "correction_source_forbidden": "提交补正方案时核对来源权限。",
    "assistant_procurement_preview_unavailable": "采购方案预演接口失败。",
    "assistant_procurement_preview_blocked": "采购方案预演接口受阻。",
    "assistant_procurement_topup_required": "工作台写接口要求明确授权补买缺口。",
    "procurement_explicit_quote_confirmation_required": "采购提交必须确认对应分项的正式报价。",
    "procurement_workspace_quote_shape_invalid": "工作台提交的报价字段不符合分项结构。",
    "onboarding_target_and_auto_flow_required": "入职方案创建要求对象和流程。",
    "assistant_onboarding_change_requires_hr_confirmation": "入职方案变更要求 HR 确认。",
    "assistant_original_preview_blocked": "原业务方案预演拒绝。",
    "assistant_observation_changed": "方案提交时核对原观察。",
    "assistant_original_submission_blocked": "原业务提交接口拒绝。",
    "assistant_followup_identity_changed": "提交后跟进身份不匹配。",
    "assistant_followup_submission_not_found": "提交后跟进找不到关联申请。",
    "assistant_followup_resync_required": "跟进游标需要重新同步。",
    "assistant_followup_scope_changed": "跟进授权范围发生变化。",
    "assistant_followup_action_stale": "跟进动作版本过期。",
    "assistant_explanation_key_conflict": "提交后解释接口幂等键冲突。",
    "assistant_followup_explanation_stale": "提交后解释事实版本过期。",
    "assistant_batch_duplicate_selection": "入职批次创建出现重复人员。",
    "assistant_batch_person_out_of_scope": "入职批次创建人员越界。",
    "assistant_batch_single_department_required": "入职批次创建要求单一部门。",
    "assistant_batch_catalog_selection_invalid": "入职批次创建商品选择不合法。",
    "assistant_batch_already_created": "入职批次创建已完成。",
    "assistant_batch_requires_unsubmitted_session": "入职批次只能使用未提交会话。",
    "assistant_batch_conversation_gone": "入职批次会话已删除。",
    "assistant_batch_use_member_sessions": "批次写接口要求使用成员会话。",
    "assistant_batch_aggregate_demand_required": "批次提交要求汇总采购需求。",
    "assistant_batch_member_target_mismatch": "批次方案目标与成员不匹配。",
    "assistant_batch_purchase_requires_new_batch": "批次方案修改采购需要新批次。",
    "assistant_personnel_candidate_stale": "人员方案提交核对候选版本。",
    "assistant_personnel_verified_candidate_required": "人员方案提交要求已核验候选。",
    "assistant_personnel_model_proposal_mismatch": "人员方案提交与核验草稿不匹配。",
    "assistant_personnel_evidence_changed": "人员方案提交时核对证据。",
    "assistant_routing_key_payload_mismatch": "入口路由接口幂等键冲突。",
    "assistant_routing_choice_mismatch": "保存首轮时核对入口路由归属、原文及所选业务。",
    "assistant_routing_choice_requires_clarification": "所选业务无法从原句单独划分，保存前需重述。",
    "assistant_routing_choice_requires_first_turn": "仅允许入口点选首轮写入，且不能附带事实。",
    "assistant_run_not_found": "读取查证接口未找到记录。",
    "assistant_run_key_payload_mismatch": "开始查证前检查幂等键。",
    "assistant_run_requires_current_saved_turn": "开始查证前要求已保存当前轮。",
    "assistant_creation_key_conflict": "会话创建幂等冲突。",
    "assistant_turn_key_payload_mismatch": "保存轮次幂等冲突。",
    "assistant_proposal_not_found": "读取或提交方案时未找到方案。",
    "assistant_proposal_key_payload_mismatch": "创建方案的幂等冲突。",
    "assistant_submitted_onboarding_requires_correction": "入职方案写接口要求补正来源。",
    "assistant_submitted_procurement_requires_successor": "采购方案写接口要求后继申请。",
    "assistant_proposal_stale_or_expired": "方案确认或提交时核对版本。",
    "assistant_observation_changed_new_proposal_required": "方案确认时要求重新生成。",
    "assistant_proposal_digest_mismatch": "方案确认时摘要不匹配。",
    "assistant_confirmation_key_conflict": "确认接口幂等冲突。",
    "assistant_confirmation_stale_or_expired": "提交接口核对确认有效期。",
    "assistant_confirmation_scope_changed": "提交接口核对确认范围。",
    "assistant_submission_not_committed": "提交结果尚未持久化。",
    "assistant_submission_key_conflict": "提交接口幂等冲突。",
    "assistant_confirmation_not_found": "提交接口找不到确认记录。",
    "assistant_confirmation_already_consumed": "提交接口确认已被使用。",
    "assistant_confirmation_digest_mismatch": "提交接口确认摘要不匹配。",
}


def run_reason_codes(source):
    codes = set()
    for node in ast.walk(ast.parse(source)):
        match node:
            case ast.Assign(targets=[ast.Tuple(elts=targets)], value=ast.Tuple(elts=values)):
                bindings = zip(targets, values, strict=True)
            case ast.Assign(targets=targets, value=value):
                bindings = ((target, value) for target in targets)
            case ast.AnnAssign(target=target, value=value):
                bindings = ((target, value),)
            case _:
                continue
        for target, value in bindings:
            if (
                isinstance(target, ast.Name)
                and target.id == "reason"
                and isinstance(value, ast.Constant)
                and isinstance(value.value, str)
            ):
                codes.add(value.value)
    return codes


def test_reason_inventory_distinguishes_status_from_reason():
    assert run_reason_codes(
        'status, mode, reason = "completed", "structured", None\n'
        'status, reason = "waiting", "tuple_rejection"\n'
        'reason = "direct_rejection"\n'
    ) == {"tuple_rejection", "direct_rejection"}


def test_every_rejection_code_has_an_explicit_disposition():
    root = Path(__file__).resolve().parents[1] / "core/assistant"
    codes = set()
    for path in root.glob("*.py"):
        codes.update(
            re.findall(
                r"ApprovalError\(\s*\d+\s*,\s*[\"\']([a-z_0-9]+)[\"\']",
                path.read_text(encoding="utf-8"),
            )
        )
    codes.update(run_reason_codes((root / "runs.py").read_text(encoding="utf-8")))
    assert codes <= REASON_KINDS.keys() | INTERFACE_ONLY.keys(), (
        codes - REASON_KINDS.keys() - INTERFACE_ONLY.keys()
    )
    assert INTERFACE_ONLY.keys() <= codes
    assert all(INTERFACE_ONLY.values())


@pytest.mark.parametrize(
    "kind,kwargs,values",
    [
        (
            "item",
            {"observations": [observation(), observation(query="", items=[PRODUCT])]},
            ["galaxy"],
        ),
        ("quantity", {"reason": "assistant_goal_quantity_unproven"}, [1, 2, 3, 4, 5]),
        (
            "person",
            {
                "result": {
                    "choices": [
                        {"person_id": "emp", "display_name": "张三", "department_id": "研发"}
                    ]
                }
            },
            ["emp"],
        ),
        (
            "date",
            {
                "reason": "assistant_personnel_time_requires_clarification",
                "today": date(2026, 11, 13),
            },
            ["2026-11-13", "2026-11-14", "2026-11-16"],
        ),
        (
            "template",
            {
                "business": "role_change",
                "reason": "assistant_personnel_target_template_unproven",
                "observations": [
                    observation(
                        tool="personnel_context",
                        items=[
                            {
                                "kind": "personnel_context",
                                "data": {"templates": [{"job_role": "工程师"}]},
                            }
                        ],
                    )
                ],
            },
            ["工程师"],
        ),
        (
            "business",
            {
                "reason": "assistant_business_change_requires_new_conversation",
                "user": {"content": "为我办理离职"},
                "allowed_businesses": ["offboarding"],
            },
            ["offboarding"],
        ),
        ("text", {"decision": Decision(intent="procurement", questions=["purpose"])}, []),
    ],
)
def test_c5_each_ask_type(kind, kwargs, values):
    ask = explain(**kwargs)["ask"]
    assert ask["type"] == kind and ask["question"]
    assert [o["value"] for o in ask["options"]] == values
    if kind == "item":
        assert ask["options"][0]["label"] == "星河工具（¥987.65）"
    if kind == "date":
        assert ask["options"][1]["label"] == "明天（11 月 14 日）"
    if kind == "person":
        assert "张三" in ask["options"][0]["label"] and "emp" in ask["options"][0]["label"]


@pytest.mark.parametrize(
    "questions,expected",
    [
        (
            [
                "purpose",
                "target_role",
                "effective_date",
                "quantity",
                "select_person",
                "select_item",
            ],
            "item",
        ),
        (["purpose", "effective_date", "quantity", "select_person"], "person"),
        (["purpose", "effective_date", "quantity"], "quantity"),
        (["purpose", "target_role", "effective_date"], "date"),
        (["purpose", "target_role"], "template"),
    ],
)
def test_c5_asks_only_highest_priority(questions, expected):
    value = explain(
        decision=Decision(intent="procurement", questions=questions), today=date(2026, 11, 13)
    )
    assert value["ask"]["type"] == expected
    assert isinstance(value["ask"], dict)


def test_c5_business_requires_exactly_one_authorized_goal():
    for content, allowed in [
        ("为我离职", []),
        ("离职并采购软件", ["offboarding", "procurement"]),
        ("换个需求", ["offboarding"]),
    ]:
        value = explain(
            user={"content": content},
            reason="assistant_business_change_requires_new_conversation",
            allowed_businesses=allowed,
        )
        assert "ask" not in value
    value = explain(
        user={"content": "申请临时权限"},
        reason="assistant_personnel_goal_conflict",
        allowed_businesses=["role_change"],
    )
    assert value["ask"]["options"][0]["value"] == "role_change"


@pytest.mark.parametrize(
    "today,monday", [(date(2026, 11, 16), "2026-11-23"), (date(2026, 12, 31), "2027-01-04")]
)
def test_c5_next_monday_is_next_week(today, monday):
    value = explain(reason="assistant_date_invalid", today=today)
    assert value["ask"]["options"][2]["value"] == monday


@pytest.mark.parametrize(
    "text,history,expected",
    [
        ("为我买一席", [], True),
        ("给我买", [], True),
        ("本人使用", [], True),
        ("我自己用", [], True),
        ("用于研发", ["为我买"], True),
        ("给同事买", [], False),
    ],
)
def test_c5_self_reference(text, history, expected):
    assert explain(user={"content": text}, history=history)["self_reference"] is expected


def test_c5_catalog_options_are_bounded_and_catalog_only():
    products = [{**PRODUCT, "data": {**PRODUCT["data"], "item_id": str(i)}} for i in range(12)]
    value = explain(
        decision=Decision(intent="procurement", questions=["select_item"]),
        observations=[observation(items=products), observation(tool="people", items=[PRODUCT])],
    )
    assert len(value["ask"]["options"]) == 10
    assert [o["value"] for o in value["ask"]["options"]] == [str(i) for i in range(10)]


def test_c5_missing_draft_person_precedes_missing_quantity():
    value = explain(
        result={
            "procurement_draft": {"item_ids": ["galaxy"], "assignee_ids": [], "purpose": "研发"}
        }
    )
    assert value["ask"]["type"] == "person"
    assert value["ask"]["options"] == []


def test_c5_one_missing_item_in_multiple_lines_still_asks_item():
    value = explain(
        result={
            "procurement_draft": {
                "item_ids": ["galaxy", ""],
                "quantity": 1,
                "purpose": "研发",
                "assignee_ids": [],
            }
        },
        observations=[observation(items=[PRODUCT])],
    )
    assert value["ask"]["type"] == "item"


@pytest.mark.parametrize("field,expected", [("quantity", "quantity"), ("purpose", "text")])
def test_c5_candidate_missing_field_without_draft(field, expected):
    line = {"item_id": "galaxy", "quantity": 1, "people": ["emp"]}
    facts = [{"field": "purpose", "value": "研发"}]
    if field == "quantity":
        line.pop("quantity")
    else:
        facts = []
    value = explain(
        result={"candidate": {"action": "prepare_procurement", "lines": [line]}, "facts": facts}
    )
    assert value["ask"]["type"] == expected
