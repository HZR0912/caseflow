"""Regression and stateful tests against the real procurement planner and reducer."""

from copy import deepcopy
from os import devnull

import pytest
from core.assistant.procurement_conversation import plan_proposal
from core.assistant.procurement_dialogue import revocation_kind
from core.assistant.procurement_interpreter import (
    AddLineOp,
    AskInquiryOp,
    ConversationalOp,
    RemoveLineOp,
    RequestQuoteOp,
    RouteOtherBusinessOp,
    SetDraftMetaOp,
    TurnProposal,
    UpdateLineOp,
    WithdrawProcurementOp,
)
from core.assistant.procurement_ops import (
    explicit_line_edit_conflict,
    explicit_single_line_removal,
    ground_line_adds,
    reduce_procurement_draft,
    sanitize_and_order_ops,
)
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.configuration import set_hypothesis_home_dir
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)

_CATALOG = [{"item_id": "ci-seat"}, {"item_id": "design-seat"}]
_ASSIGNEES = {"Kim": ["emp"], "Sam": ["ops"], "Both": ["emp", "ops"]}


def _proposal(*ops):
    return TurnProposal(schema_version=2, ops=list(ops))


def _reduce(draft, *ops):
    return reduce_procurement_draft(draft, ops, catalog=_CATALOG, resolved_assignees_map=_ASSIGNEES)


@pytest.mark.parametrize("value", ["自己使用", "自用", "本人使用", "用于‘本人使用’"])
@pytest.mark.parametrize("initial", [None, "个人开发环境维护"])
def test_self_use_metadata_does_not_supply_or_replace_business_purpose(value, initial):
    draft = {"purpose": initial} if initial else {}
    op = SetDraftMetaOp(op="set_draft_meta", purpose=value, budget_cents=30000)
    result = _reduce(draft, op).draft
    assert result.get("purpose") == initial
    assert result["budget_cents"] == 30000
    real = SetDraftMetaOp(op="set_draft_meta", purpose="个人开发环境维护")
    assert _reduce(result, real).draft["purpose"] == real.purpose


_CONFLICT_LINES = [
    {"line_id": "L1", "item_id": "ci-seat", "quantity": 1, "assignee_ids": ["emp", "peer"]},
    {"line_id": "L2", "item_id": "observability-seat", "quantity": 1, "assignee_ids": ["emp"]},
    {"line_id": "L3", "item_id": "code-seat", "quantity": 1},
]
_CONFLICT_CATALOG = [
    {"item_id": "ci-seat", "name": "持续集成席位", "aliases": ["Continuous Integration"]},
]


_REMOVAL_LINES = [
    {"line_id": "L1", "item_id": "design-seat", "assignee_ids": ["emp"]},
    {"line_id": "L2", "item_id": "ci-seat", "assignee_ids": ["intern"]},
]


@pytest.mark.parametrize(
    "text",
    [
        "只删除已有的 ci-seat 行（使用人 intern），保留 design-seat 行。",
        "把已有的 ci-seat 那一行删掉，design-seat 行保留不变。",
        "将 ci-seat 行移除；保留 design-seat 行不变。谢谢！",
        "去掉 「ci-seat」 行（使用人为 intern），design-seat 行（emp）保持不变。",
        "好的，移除 `CI-SEAT` 行 (intern)，麻烦了。",
        "保留 design-seat 行（使用人 emp）不变，删除持续集成席位。",
        "删除 ci-seat",
        "删除 ci-seat 的行",
        "删除 ci-seat 的那一行，保留 design-seat 的行。",
        "把已有的 ci-seat 的那一行删掉，design-seat 的行保留不变。",
        "只删除已有的 ci-seat 的行（使用人 intern），保留 design-seat 行。",
        "只删除使用人为 intern 的 ci-seat 行，同时保留 design-seat 行。",
        "只删除使用人为 intern 的 ci-seat 这行，保留 design-seat 行。",
        "只删除使用人为 intern 的 ci-seat 一行，继续保留 design-seat 行。",
        "只删除已有的使用人为 intern 的 ci-seat 行，继续保留 design-seat 行。",
        "只删除使用人为 intern 的已有 ci-seat 行，保留给 emp 的 design-seat 行。",
        "删除使用人 intern 的 ci-seat 采购行，保留 design-seat 申请行。",
        "删除使用人：intern 的那条 ci-seat 行，design-seat 行继续保留原样。",
        "删除给 intern 的 ci-seat 行，保留为 emp 的 design-seat 行。",
        "删除为 intern 的 ci-seat 行，保留 emp 的 design-seat 行。",
        "删除 intern 的 ci-seat 行，保留 design-seat 行。",
    ],
)
def test_single_line_removal_exactly_resolves_existing_sku(text):
    assert explicit_single_line_removal(text, _REMOVAL_LINES, catalog=_CONFLICT_CATALOG) == (
        RemoveLineOp(op="remove_line", target_line_id="L2", target_item_id="ci-seat")
    )


@pytest.mark.parametrize(
    "text",
    [
        "把 ci-seat 改为两席并删除它，软件采购审批门槛是多少？",
        "把 ci-seat 的使用人改为 emp，又删除 ci-seat；可复用席位还有吗？",
        "把 ci-seat 改为两席，并删除 ci-seat",
        "把 design-seat 的使用人改为 peer，再删除 ci-seat 行",
        "删除 ci-seat 的使用人 intern",
        "删除 ci-seat 行的使用人 intern",
        "把 intern 从 ci-seat 行删掉",
        "删掉给 intern 的使用人",
        "删掉使用人为 intern 的 ci-seat 行的使用人",
        "只删除使用人为 peer 的 ci-seat 行",
        "只删除给 peer 的 ci-seat 行",
        "只删除给使用人为 intern 的 ci-seat 行",
        "只删除已有的 ci-seat 的行（使用人 peer），保留 design-seat 行。",
        "只删除使用人为 intern 的 ci-seat 行（peer）",
        "只删除使用人为 intern 的 ci-seat 行（intern）",
        "删除给 intern 的 ci-seat 行，保留给 intern 的 design-seat 行",
        "删除给 intern 的 ci-seat 行，同时保留给 intern 的 ci-seat 行",
        "删除给 intern 的 ci-seat 行，继续保留给 emp 的 design-seat 行（emp）",
        "不要删除给 intern 的 ci-seat 行，同时保留 design-seat 行",
        "可以删除使用人为 intern 的 ci-seat 行吗？",
        "只有超预算才删除给 intern 的 ci-seat 行",
        "同事说只删除给 intern 的 ci-seat 行",
        "删除给 intern 的 ci-seat 行，同时把 design-seat 的使用人改为 peer",
        "删除给 intern 的 ci-seat 行，继续购买 observability-seat 行",
        "删除给 intern 的 ci-seat 行，同时查一下 design-seat 的价格",
        "删除给 intern 的 ci-seat 行，继续保留 design-seat 行并补充用途",
        "删除给 intern 的 ci-seat 行，同时取消整单",
        "删除给 intern 的 ci-seat 行，同时为当前草稿取正式报价",
        "删除 ci-seat 行（使用人 peer）",
        "删除 ci-seat 行（使用人为 intern 和 peer）",
        "删除 ci-seat 行，保留 design-seat 行（intern）",
        "不要删除 ci-seat 行",
        "要删除 ci-seat 行吗？",
        "删除 ci-seat 行？保留 design-seat 行。",
        "如果超预算就删除 ci-seat 行",
        "如果超预算，删除 ci-seat 行",
        "同事建议删除 ci-seat 行",
        "同事建议：‘删除 ci-seat 行’",
        "‘删除 ci-seat 行’",
        "删除 ci-seat 行，保留 ci-seat 行",
        "删除 ci-seat 行，删除 design-seat 行",
        "删除 ci-seat 行，再买 observability-seat",
        "删除 ci-seat 行，查一下 design-seat 的价格",
        "删除 ci-seat 行，查可用库存",
        "删除 ci-seat 行，用途是构建验证",
        "删除 ci-seat 行，预算上限 300 元",
        "删除 ci-seat 行，取消整单",
        "删除 ci-seat 行，为当前草稿取正式报价",
        "删除 ci-seat 行，后面怎么处理",
        "删除 L2",
        "删除 observability-seat",
        "先保留 design-seat 行",
    ],
)
def test_single_line_removal_does_not_partially_apply_unrecognized_turns(text):
    assert explicit_single_line_removal(text, _REMOVAL_LINES) is None


def test_single_line_removal_preserves_last_line_and_rejects_ambiguous_names():
    duplicate = {**_REMOVAL_LINES[1], "line_id": "L3", "assignee_ids": ["peer"]}
    assert explicit_single_line_removal("删除 ci-seat", _REMOVAL_LINES[1:]) is None
    assert (
        explicit_single_line_removal("删除 ci-seat 行（intern）", [*_REMOVAL_LINES, duplicate])
        is None
    )
    catalog = [*_CONFLICT_CATALOG, {"item_id": "other-seat", "name": "持续集成席位"}]
    assert explicit_single_line_removal("删除持续集成席位", _REMOVAL_LINES, catalog=catalog) is None


def test_single_line_removal_requires_exact_assignee_set():
    lines = [_REMOVAL_LINES[0], {**_REMOVAL_LINES[1], "assignee_ids": ["intern", "peer"]}]
    assert explicit_single_line_removal("删除 ci-seat 行（使用人 peer、intern）", lines)
    assert explicit_single_line_removal("删除给 peer 和 intern 的 ci-seat 采购行", lines)
    assert explicit_single_line_removal("删除给 intern 的 ci-seat 采购行", lines) is None
    assert explicit_single_line_removal("删除 ci-seat 行（使用人 intern）", lines) is None


@pytest.mark.parametrize(
    ("text", "lines", "expected"),
    [
        (
            "请把 ci-seat 的数量改成 2 席，同时删除 ci-seat。另请说明软件采购审批门槛。",
            _CONFLICT_LINES,
            ("L1",),
        ),
        (
            "把 observability-seat 行的使用人改为 peer，又删除该行；可复用席位还有吗？",
            _CONFLICT_LINES[1:2],
            ("L2",),
        ),
        ("把 ci-seat 改成 2 席，同时把这一行删掉", _CONFLICT_LINES[:1], ("L1",)),
        ("把 ci-seat 改成 2 席，同时删除同一行", _CONFLICT_LINES[:1], ("L1",)),
        ("把 ci-seat 改成 2 席，同时删除同一行", _CONFLICT_LINES, None),
        ("把持续集成席位加到两席，取消 L1", _CONFLICT_LINES, ("L1",)),
        ('将 "Continuous Integration" 增加 1 席；移除第1行', _CONFLICT_LINES, ("L1",)),
        ("L1 换给 emp，并去掉 ci-seat 这一行", _CONFLICT_LINES, ("L1",)),
        ("把这一行改成给 peer，再把它删掉", _CONFLICT_LINES[:1], ("L1",)),
        ("ci-seat 分配给 peer，又删除 ci-seat", _CONFLICT_LINES, ("L1",)),
        ("把 ci-seat 改成两席并删除", _CONFLICT_LINES, ("L1",)),
        ("把 ci-seat 改为 2 席，并删除", _CONFLICT_LINES, ("L1",)),
        ("把 ci-seat 改为 2 席并删除它", _CONFLICT_LINES, ("L1",)),
        ("把 ci-seat 改为 2 席，并删除它", _CONFLICT_LINES, ("L1",)),
        ("把 ci-seat 改为 2 席、再删除", _CONFLICT_LINES, ("L1",)),
        ("把 ci-seat 和 code-seat 改为 2 席，并删除", _CONFLICT_LINES, None),
        ("把 ci-seat 改为 2 席，把 code-seat 改为 2 席，删除", _CONFLICT_LINES, None),
        ("把 ci-seat 改为 2 席。再删除", _CONFLICT_LINES, None),
        ("把 ci-seat 改为 2 席，删除它", _CONFLICT_LINES, None),
        ("调整原来 ci-seat 的数量为 2 席就行，删掉该条 ci-seat 吧", _CONFLICT_LINES, ("L1",)),
        ("请帮我把已有 ci-seat 扩至 2 席，再把原来那条明细删了", _CONFLICT_LINES[:1], ("L1",)),
        ("麻烦把现有 ci-seat 修改为 2 席，再撤掉这一明细", _CONFLICT_LINES[:1], ("L1",)),
        ("把当前 ci-seat 增加到 2 席且去除它请问软件采购审批门槛？", _CONFLICT_LINES, ("L1",)),
        ("把原本的 ci-seat 变为两席，把它删掉，库存？", _CONFLICT_LINES[:1], ("L1",)),
        (" ci-seat 改成两席并删除这行的使用人", _CONFLICT_LINES[:1], None),
        (" ci-seat 改成两席并去除其使用人", _CONFLICT_LINES[:1], None),
        ("把 ci-seat 调为 2 席，测试时再删除 ci-seat", _CONFLICT_LINES, None),
        ("ci-seat 的数量为 2 席，删除 ci-seat", _CONFLICT_LINES, None),
        ("当前 ci-seat 的数量为 2 席，删除 ci-seat", _CONFLICT_LINES, None),
        ("把 ci-seat 改为 2 席，不再删除 ci-seat，审批门槛？", _CONFLICT_LINES, None),
        ("把 ci-seat 改为 2 席，ci-seat 不要了，审批门槛？", _CONFLICT_LINES, None),
        ("把 ci-seat 改为 2 席并删除 ci-seat，取消整单", _CONFLICT_LINES, None),
        ("把 ci-seat 改为 2 席并删除 ci-seat，取消本次采购", _CONFLICT_LINES, None),
        ("把 ci-seat 改为 2 席并删除 ci-seat。请问，能取消整单吗？", _CONFLICT_LINES, ("L1",)),
        ("把 ci-seat 改为 2 席还要删除它？库存多少？", _CONFLICT_LINES[:1], None),
        ("请问，把 ci-seat 调为 2 席并删除它，软件采购审批门槛？", _CONFLICT_LINES[:1], None),
        ("备注写为把 ci-seat 调为 2 席并删除它，软件采购审批门槛？", _CONFLICT_LINES[:1], None),
        ("有人说把 ci-seat 改为 2 席并删除它，另请说明审批门槛？", _CONFLICT_LINES[:1], None),
        ("请把 ci-seat-legacy 改为 2 席并删除 ci-seat", _CONFLICT_LINES, None),
        ("不要把 ci-seat 改成两席并删除 ci-seat；请把 ci-seat 改成 2 席", _CONFLICT_LINES, None),
        ("把 ci-seat 改成两席。用于演练，删除 ci-seat", _CONFLICT_LINES, None),
        ("把 code-seat 改到 2 席，删除 observability-seat", _CONFLICT_LINES, None),
        ("把 ci-seat 改成 2 席", _CONFLICT_LINES, None),
        ("删除 ci-seat", _CONFLICT_LINES, None),
        ("把 peer 从这行去掉，ci-seat 数量改成 1 席", _CONFLICT_LINES[:1], None),
        ("删除 ci-seat 的 peer，ci-seat 改成 1 席", _CONFLICT_LINES, None),
        ("ci-seat 的 peer 删掉，ci-seat 改成 1 席", _CONFLICT_LINES, None),
        ("把 ci-seat 改成 2 席，不要删这一行", _CONFLICT_LINES[:1], None),
        ("把 ci-seat 改成 2 席，不用删除 ci-seat", _CONFLICT_LINES, None),
        ("别改 ci-seat 数量到 2 席，删除 ci-seat", _CONFLICT_LINES, None),
        ("把 ci-seat 改成 2 席，能不能删掉这一行？", _CONFLICT_LINES[:1], None),
        ("可以把 ci-seat 改成 2 席吗？删除 ci-seat", _CONFLICT_LINES, None),
        ("同事说把 ci-seat 改成 2 席，删除 ci-seat", _CONFLICT_LINES, None),
        ("同事建议‘把 ci-seat 改成 2 席’，把 ci-seat 删掉", _CONFLICT_LINES, None),
        ("‘删除 ci-seat’，把 ci-seat 改成 2 席", _CONFLICT_LINES, None),
        ("用途：演练，把 ci-seat 改成 2 席，删除 ci-seat", _CONFLICT_LINES, None),
        ("ci-seat 的用途改成构建验证；删除 ci-seat", _CONFLICT_LINES, None),
        ("备注写为『删除 ci-seat』，把 ci-seat 改成两席", _CONFLICT_LINES, None),
        ("把这一行改成 2 席并删掉这一行", _CONFLICT_LINES, None),
        ("把 ci-seat 改成 2 席，再把这一行删掉", _CONFLICT_LINES, None),
        ("把 ci-seat 改成 2 席，删除 ci-seat", [], None),
        (
            "把 ci-seat 改成 2 席，删除 ci-seat",
            [*_CONFLICT_LINES, {"line_id": "L4", "item_id": "ci-seat"}],
            None,
        ),
        ("先取消不买了", _CONFLICT_LINES, None),
        ("先不买了", _CONFLICT_LINES, None),
        ("把 ci-seat 改成 2 席，删除 ci-seat。算了，先不买了", _CONFLICT_LINES, None),
    ],
)
def test_explicit_line_edit_conflict_uses_only_definite_existing_targets(text, lines, expected):
    before = deepcopy(lines)
    assert explicit_line_edit_conflict(text, lines, catalog=_CONFLICT_CATALOG) == expected
    assert lines == before


_L04_POLICY_TAIL = "，另外请问软件采购的审批门槛是多少？"


@pytest.mark.parametrize(
    "edit",
    [
        "把 ci-seat 改成 2 席，又要把这一行删掉",
        "既要把 ci-seat 改为 2 席，又要把这一行删除",
        "把现有 ci-seat 改为 2 席，同时删除这条需求",
        "把 ci-seat 数量改成 2 席，但同时又想删除这一行",
        "我想把 ci-seat 数量调整为 2 席，又想删掉这条 ci-seat",
        "将 ci-seat 改为 2 席，并且移除这条 ci-seat 记录",
        "请把 ci-seat 改成 2 席，同时删掉这笔 ci-seat",
        "把 ci-seat 改到 2 席，同时把 ci-seat 这项删掉",
        "ci-seat 从 1 席改成 2 席，同时把 ci-seat 删除",
    ],
)
def test_l04_followup_conflict_with_independent_policy_question(edit):
    assert explicit_line_edit_conflict(edit + _L04_POLICY_TAIL, _CONFLICT_LINES[:1]) == ("L1",)


@pytest.mark.parametrize(
    "text",
    [
        "既要求把已有 ci-seat 行改为两席，又要求删除该行" + _L04_POLICY_TAIL,
        "既把刚才的 ci-seat 行变更为两席，又删除原行" + _L04_POLICY_TAIL,
        "一方面希望把之前的 ci-seat 更新到 2 个席位，另一方面同步移除同一条明细" + _L04_POLICY_TAIL,
        "先是想要把上述 ci-seat 扩充至两席，又需要删掉该记录" + _L04_POLICY_TAIL,
        "需要把 emp 的 ci-seat 行改为两席，一起删掉此项" + _L04_POLICY_TAIL,
        "要求把给 emp 的 ci-seat 加成两席，又想删去那明细" + _L04_POLICY_TAIL,
        "同一条 ci-seat 明细，请改为两席并删除它" + _L04_POLICY_TAIL,
        "针对已有 ci-seat 行，既改为两席，又删除该行" + _L04_POLICY_TAIL,
        "请问软件采购的审批门槛是多少，我要把 ci-seat 改为两席并删除它？",
        "我既要求把已有 ci-seat 行改为两席，又要求删除该行" + _L04_POLICY_TAIL,
        "我把 ci-seat 改为两席，再删除该行" + _L04_POLICY_TAIL,
        "我将 ci-seat 改为两席，同时删除该行" + _L04_POLICY_TAIL,
        "请同时把 ci-seat 改为两席并删除它" + _L04_POLICY_TAIL,
        "把 emp 的已有 ci-seat 行改为两席，再删除该行" + _L04_POLICY_TAIL,
    ],
)
def test_l04_same_line_conflict_still_preserves_an_inquiry_only_plan(text):
    inquiry = AskInquiryOp(op="ask_inquiry", topic="policy", question="软件采购的审批门槛是多少？")
    lines = _CONFLICT_LINES[:1]
    assert explicit_line_edit_conflict(text, lines) == ("L1",)
    plan = plan_proposal(_proposal(inquiry), {"lines": lines}, utterance=text)
    assert plan.conflict_clarify and plan.conflict_reason == "update_and_remove_same_line"
    assert plan.inquiries == plan.policy_inquiries == [inquiry]
    assert plan.ordered_write_ops == [] and plan.requires_procurement_admit


@pytest.mark.parametrize(
    "label",
    [
        "原行",
        "同一条",
        "同一明细",
        "同一条明细",
        "该明细",
        "此明细",
        "这明细",
        "那明细",
        "这一记录",
        "该记录",
        "此记录",
        "这条记录",
        "那条记录",
        "该项",
        "此项",
    ],
)
def test_new_line_labels_resolve_only_when_a_target_is_unique(label):
    text = f"既把 ci-seat 改为两席，又要求删除{label}"
    assert explicit_line_edit_conflict(text, _CONFLICT_LINES[:1]) == ("L1",)
    assert explicit_line_edit_conflict(text, _CONFLICT_LINES[:2]) is None


@pytest.mark.parametrize(
    "verb", ["变更为", "更新成", "增为", "增加成", "扩为", "扩充至", "加为", "加到"]
)
def test_quantity_synonyms_keep_their_item_binding(verb):
    text = f"想把为 emp 的 ci-seat {verb} 2 个席位，又要删除 ci-seat"
    assert explicit_line_edit_conflict(text, _CONFLICT_LINES[:2]) == ("L1",)


def test_n05_explicit_topic_binds_recipient_edit_and_deletion_with_inventory_read():
    text = "针对已有 ci-seat 行，既把使用人改为 peer，又要求删除此记录，ci-seat 还有可复用席位吗？"
    lines = _CONFLICT_LINES[:2]
    assert explicit_line_edit_conflict(text, lines) == ("L1",)
    inquiry = AskInquiryOp(
        op="ask_inquiry", topic="reusable_license", question="还有可复用席位吗？"
    )
    plan = plan_proposal(_proposal(inquiry), {"lines": lines}, utterance=text)
    assert plan.conflict_clarify and plan.inquiries == [inquiry] and plan.ordered_write_ops == []


@pytest.mark.parametrize(
    "text",
    [
        "可以把 ci-seat 改为两席并删除吗？",
        "请问软件采购的审批门槛是多少，可以把 ci-seat 改为两席并删除吗？",
        "请问软件采购的审批门槛是多少，可以把 ci-seat 改为两席并删除？",
        "请问软件采购的审批门槛是多少，ci-seat 能否改为两席，又要删除该行？",
        "请问软件采购的审批门槛是多少，同事要求把 ci-seat 改为两席并删除它？",
        "请问软件采购的审批门槛是多少，备注：针对 ci-seat 明细，改为两席并删除它？",
        "请问软件采购的审批门槛是多少，针对 ci-seat 明细，改为两席，不要删除该行？",
        "针对 ci-seat 明细，改为两席，又要求删除该明细的使用人",
        "针对 ci-seat 明细，改为两席，又要删除 ci-seat，取消整单",
        "针对 ci-seat 明细。改为两席并删除它",
        "既把同事的 ci-seat 改为两席，又要求删除该项",
        "同事要求既把 ci-seat 改为两席，又要求删除该项",
        "用途：既把 ci-seat 改为两席，又要删除该项",
        "针对 ci-seat 明细，既改为两席，又删除 observability-seat",
        "针对 ci-seat 明细，既把 observability-seat 改为两席，又删除该行",
        "针对 ci-seat 和 observability-seat，既改为两席，又删除 ci-seat",
        "针对第1行，第2行，既改为两席，又删除第1行",
        "针对 ci-seat 明细，针对 observability-seat 明细，既改为两席，又删除 ci-seat",
        "我既要求把 ci-seat 改为两席，又不许删除该行" + _L04_POLICY_TAIL,
        "我将 ci-seat 改为两席，但只删除 observability-seat" + _L04_POLICY_TAIL,
        "请同时不要把 ci-seat 改为两席并删除它" + _L04_POLICY_TAIL,
        "把 emp 的已有 ci-seat 行改为两席，再删除使用人 emp" + _L04_POLICY_TAIL,
    ],
)
@pytest.mark.parametrize("lines", [_CONFLICT_LINES[:1], _CONFLICT_LINES[:2]], ids=["one", "two"])
def test_new_conflict_forms_do_not_weaken_negative_guards(text, lines):
    assert explicit_line_edit_conflict(text, lines) is None


def test_duplicate_sku_is_not_disambiguated_by_topic_text():
    text = "针对已有 ci-seat 行，既改为两席，又删除该行"
    lines = [*_CONFLICT_LINES[:1], {"line_id": "L4", "item_id": "ci-seat"}]
    assert explicit_line_edit_conflict(text, lines) is None


@pytest.mark.parametrize("verb", ["改成", "改为", "改到", "调为"])
def test_quantity_edit_accepts_a_previous_value(verb):
    text = f"ci-seat 的数量从一席{verb}两席，同时删除 ci-seat"
    assert explicit_line_edit_conflict(text, _CONFLICT_LINES[:2]) == ("L1",)


@pytest.mark.parametrize("label", ["这条需求", "这一行", "同一行"])
@pytest.mark.parametrize("join", ["，又要", "又要"])
def test_l04_ambiguous_deictic_delete_does_not_resolve_in_a_two_line_draft(label, join):
    text = f"既要把 ci-seat 改为 2 席{join}删除{label}{_L04_POLICY_TAIL}"
    assert explicit_line_edit_conflict(text, _CONFLICT_LINES[:2]) is None


@pytest.mark.parametrize(
    "text",
    [
        "既要把 code-seat 改为 2 席，又要移除这条 observability-seat 记录",
        "既要把 ci-seat 改成 2 席，又想把这条 ci-seat 的使用人删掉",
        "把 ci-seat 改成 2 席，但同时又不想删这一行",
        "把 ci-seat 改成 2 席，又不要删这条需求",
        "把 ci-seat 改成 2 席，但同时又不用删这一行",
        "把 ci-seat 改成 2 席，又要不要删这一行？",
        "把 ci-seat 改成 2 席，又想不想删这一行？",
        "把 ci-seat 改成 2 席，又要不要删这一行",
        "把 ci-seat 改成 2 席，又想不想删这一行",
        "对方说既要把 ci-seat 改成 2 席，又想删除这条需求",
        "把 ci-seat 改成 2 席，又说「又要删掉这条 ci-seat 记录」",
        "备注：既要把 ci-seat 改成 2 席，又想删除这条需求",
        "ci-seat 从 1 席到 2 席，同时删除 ci-seat",
        "既要把 ci-seat 改成 2 席，又想删除这条需求。先取消不买了",
        "既要把 ci-seat 改成 2 席，又想删除这条需求。先不买了",
        "既要把 ci-seat 改成 2 席，又想删除这条需求。取消整单",
    ],
)
def test_l04_new_forms_preserve_negative_guards(text):
    lines = _CONFLICT_LINES[1:] if text.startswith("既要把 code-seat") else _CONFLICT_LINES[:1]
    assert explicit_line_edit_conflict(text + _L04_POLICY_TAIL, lines) is None


@pytest.mark.parametrize(
    "edit",
    [
        "把 ci-seat 改为 2 席，删除这一行",
        "我要把原有 ci-seat 改为 2 席并删除这一行",
        "把 ci-seat 增到 2 席，删除该行",
        "把 ci-seat 调为 2 席，删除该行",
        "把 ci-seat 改为 2 席，去除这一行",
        "把 ci-seat 调为 2 席，去除这一行",
        "把 ci-seat 改为 2 席，删除此行",
        "把 ci-seat 改为 2 席，再删除这条明细",
        "把 ci-seat 改为 2 席并删除它",
        "把 ci-seat 改为 2 席并删除",
    ],
)
def test_l04_inquiry_only_proposal_recognizes_natural_conflict(edit):
    inquiry = AskInquiryOp(op="ask_inquiry", topic="policy", question="软件采购审批门槛？")
    state = {"item_id": "ci-seat", "quantity": 1, "assignee_ids": ["emp"]}
    plan = plan_proposal(_proposal(inquiry), state, utterance=f"{edit}，请问软件采购审批门槛？")
    assert plan.conflict_clarify and plan.conflict_reason == "update_and_remove_same_line"
    assert plan.inquiries == plan.policy_inquiries == [inquiry]
    assert plan.ordered_write_ops == [] and plan.requires_procurement_admit


@pytest.mark.parametrize("writes", [(), ("update",), ("remove",), ("update", "remove")])
@pytest.mark.parametrize("topic", ["policy", "reusable_license"])
def test_plan_proposal_preserves_inquiry_for_text_conflict_even_with_missing_ops(writes, topic):
    policy = topic == "policy"
    sku = "ci-seat" if policy else "observability-seat"
    text = (
        "请把持续集成席位改成 2 席，同时删掉这一行。审批门槛是什么？"
        if policy
        else "请把 observability-seat 的使用人改为 peer，同时删除该行。还有可复用席位吗？"
    )
    state = {"item_id": sku, "quantity": 1, "assignee_ids": ["emp"]}
    original = deepcopy(state)
    available = {
        "update": UpdateLineOp(
            op="update_line", target_item_id=sku, quantity=2, recipients=["peer"]
        ),
        "remove": RemoveLineOp(op="remove_line", target_line_id="L1"),
    }
    inquiry = AskInquiryOp(
        op="ask_inquiry", topic=topic, question="请查询", item_id=None if policy else sku
    )
    proposal = _proposal(*(available[k] for k in writes), inquiry)
    plan = plan_proposal(proposal, state, utterance=text, catalog=_CONFLICT_CATALOG)

    assert plan.conflict_clarify and plan.conflict_reason == "update_and_remove_same_line"
    assert plan.ordered_write_ops == [] and plan.suppress_irreversible
    assert plan.inquiries == [inquiry] and plan.policy_inquiries == ([inquiry] if policy else [])
    assert plan.requires_procurement_admit and plan.has_write_op == bool(writes)
    assert plan.recipients_to_check == (["peer"] if "update" in writes else [])
    assert state == original
    assert plan_proposal(proposal, state).conflict_clarify == (len(writes) == 2)


def test_plan_proposal_allows_edit_and_remove_of_distinct_lines():
    update = UpdateLineOp(op="update_line", target_item_id="code-seat", quantity=2)
    remove = RemoveLineOp(op="remove_line", target_item_id="observability-seat")
    plan = plan_proposal(
        _proposal(update, remove),
        {"lines": _CONFLICT_LINES},
        utterance="把 code-seat 改到 2 席，删除 observability-seat",
    )
    assert not plan.conflict_clarify
    assert plan.ordered_write_ops == [remove, update]


def test_c02_append_unselected_line_keeps_existing_ci_quantity():
    draft = {"lines": [{"item_id": "ci-seat", "quantity": 4}]}
    result = _reduce(draft, AddLineOp(op="add_line", quantity=1))
    assert draft == {"lines": [{"item_id": "ci-seat", "quantity": 4}]}
    assert [
        (line["line_id"], line["item_id"], line["quantity"]) for line in result.draft["lines"]
    ] == [
        ("L1", "ci-seat", 4),
        ("L2", None, 1),
    ]
    assert (result.ask_type, result.pending_item_line_id) == ("item", "L2")
    selected = _reduce(
        result.draft, UpdateLineOp(op="update_line", target_line_id="L2", new_item_id="design-seat")
    )
    assert selected.pending_item_line_id is None
    assert selected.ask_type is None
    assert selected.draft["lines"][0]["quantity"] == 4


def test_g07_preferred_reuse_is_soft_and_updates_are_incremental():
    result = _reduce(
        {"intent": "start"},
        AddLineOp(
            op="add_line",
            item_id="design-seat",
            quantity=3,
            recipients=["Kim"],
            reuse_mode="preferred",
            shortfall_policy="topup_fixed",
            topup_limit=1,
        ),
    )
    assert result.draft["intent"] == "start"
    assert not result.hard_condition
    edited = _reduce(
        result.draft,
        UpdateLineOp(
            op="update_line",
            quantity=None,
            reuse_mode=None,
            topup_limit=None,
            recipients=["Both"],
            recipients_mode="append",
        ),
    )
    line = edited.draft["lines"][0]
    assert (line["quantity"], line["assignee_ids"]) == (3, ["emp", "ops"])
    assert (line["reuse_mode"], line["shortfall_policy"], line["topup_limit"]) == (
        "preferred",
        "topup_fixed",
        1,
    )
    for change in (
        UpdateLineOp(op="update_line", reuse_mode="required"),
        UpdateLineOp(op="update_line", shortfall_policy="block"),
    ):
        hard = _reduce(edited.draft, change)
        assert hard.hard_condition and hard.draft["lines"][0]["hard_condition"]
    cleared = _reduce(edited.draft, UpdateLineOp(op="update_line", recipients=[]))
    assert cleared.draft["lines"][0]["assignee_ids"] == []


@pytest.mark.parametrize(
    "text",
    [
        "如果库存不足 2 席就先不买了",
        "库存不足就停止办理，绝不补购",
        "如果库存不够，先不买了。",
        "只有库存够才办，否则先不买",
    ],
)
def test_inventory_condition_keeps_hard_reuse_and_inquiry_in_the_plan(text):
    add = AddLineOp(
        op="add_line",
        item_id="ci-seat",
        quantity=2,
        recipients=["Both"],
        reuse_mode="required",
        shortfall_policy="block",
    )
    inquiry = AskInquiryOp(op="ask_inquiry", topic="policy", question="采购的审批门槛是什么？")
    assert revocation_kind(text) is None
    plan = sanitize_and_order_ops(_proposal(add, inquiry))
    assert not plan.requested_withdraw
    assert list(plan.inquiries) == [inquiry]
    result = _reduce({}, *plan.ordered_write_ops)
    assert result.hard_condition
    (line,) = result.draft["lines"]
    assert (
        line["quantity"],
        line["assignee_ids"],
        line["reuse_mode"],
        line["shortfall_policy"],
    ) == (
        2,
        ["emp", "ops"],
        "required",
        "block",
    )


def test_h09_only_business_turns_strip_chitchat():
    chitchat = ConversationalOp(op="chitchat")
    inquiry = AskInquiryOp(op="ask_inquiry", topic="directory_price", question="Price?")
    add = AddLineOp(op="add_line", item_id="ci-seat")
    plan = sanitize_and_order_ops(_proposal(chitchat, inquiry, add))
    assert plan.conversational_ops == []
    assert plan.inquiries == [inquiry] and plan.ordered_write_ops == [add]
    assert sanitize_and_order_ops(_proposal(chitchat)).conversational_ops == [chitchat]


def test_h11_collects_full_recipient_scope_before_any_inquiry():
    add = AddLineOp(op="add_line", item_id="ci-seat", recipients=["Kim", "Sam", "Kim"])
    update = UpdateLineOp(op="update_line", target_line_id="L1", recipients=["Sam", "Unknown"])
    policy = AskInquiryOp(op="ask_inquiry", topic="policy", question="What is allowed?")
    plan = sanitize_and_order_ops(_proposal(add, policy, update))
    assert plan.has_write_op and plan.requires_procurement_admit
    assert plan.recipients_to_check == ["Kim", "Sam", "Unknown"]
    assert plan.inquiries == plan.policy_inquiries == [policy]
    price = AskInquiryOp(op="ask_inquiry", topic="directory_price", question="Price?")
    denied = sanitize_and_order_ops(_proposal(price, add, policy), validation_denied=True)
    assert denied.ordered_write_ops == [] and denied.policy_inquiries == [policy]
    assert not sanitize_and_order_ops(_proposal(price)).requires_procurement_admit
    assert not sanitize_and_order_ops(_proposal(price)).policy_inquiries


def test_h12_metadata_before_lines_and_reversible_removal_update_add_order():
    draft = {"lines": [{"line_id": "L1", "item_id": "ci-seat", "quantity": 1}]}
    add = AddLineOp(op="add_line", item_id="design-seat", quantity=1)
    remove = RemoveLineOp(op="remove_line", target_line_id="L1")
    meta = SetDraftMetaOp(
        op="set_draft_meta", purpose="Test", budget_cents=0, deferred_assignment=False
    )
    plan = sanitize_and_order_ops(_proposal(add, remove, meta), draft=draft)
    assert plan.ordered_write_ops == [meta, remove, add]
    result = _reduce(draft, *plan.ordered_write_ops)
    assert result.draft["purpose"] == "Test"
    assert result.draft["budget_cents"] == 0
    assert result.draft["deferred_assignment"] is False
    assert result.draft["lines"][0]["line_id"] == "L2"
    update = UpdateLineOp(op="update_line", target_line_id="L2", quantity=2)
    plan = sanitize_and_order_ops(_proposal(add, update, remove), draft=result.draft)
    assert plan.ordered_write_ops == [remove, update, add]


@pytest.mark.parametrize(
    ("first", "second", "reason"),
    [
        (
            WithdrawProcurementOp(
                op="withdraw_procurement",
            ),
            AddLineOp(
                op="add_line",
            ),
            "withdrawal_with_draft_edit",
        ),
        (
            UpdateLineOp(op="update_line", target_item_id="ci-seat"),
            RemoveLineOp(op="remove_line", target_line_id="L1"),
            "update_and_remove_same_line",
        ),
        (
            UpdateLineOp(
                op="update_line",
            ),
            RemoveLineOp(op="remove_line", target_line_id="L1"),
            "update_and_remove_same_line",
        ),
    ],
)
def test_conflicts_block_all_writes(first, second, reason):
    plan = sanitize_and_order_ops(
        _proposal(first, second), draft={"lines": [{"line_id": "L1", "item_id": "ci-seat"}]}
    )
    assert plan.conflict_clarify and plan.conflict_reason == reason
    assert plan.ordered_write_ops == [] and plan.suppress_irreversible


@pytest.mark.parametrize(
    "action",
    [
        RequestQuoteOp(
            op="request_quote",
        ),
        WithdrawProcurementOp(op="withdraw_procurement", scope="topup"),
    ],
)
def test_irreversible_ops_are_last_and_fail_closed_after_validation(action):
    edit = SetDraftMetaOp(op="set_draft_meta", purpose="Test")
    policy = AskInquiryOp(op="ask_inquiry", topic="policy", question="What is allowed?")
    plan = sanitize_and_order_ops(_proposal(action, edit))
    assert plan.ordered_write_ops == [edit, action]
    assert plan.requested_quote is isinstance(action, RequestQuoteOp)
    assert plan.requested_withdraw is isinstance(action, WithdrawProcurementOp)
    mixed = sanitize_and_order_ops(_proposal(action, edit, policy))
    missing = sanitize_and_order_ops(_proposal(action, edit), missing_slots=True)
    denied = sanitize_and_order_ops(_proposal(action, edit), validation_denied=True)
    for suppressed, remaining in ((mixed, [edit]), (missing, [edit]), (denied, [])):
        assert suppressed.suppress_irreversible
        assert suppressed.suppressed_irreversible_ops == [action]
        assert suppressed.ordered_write_ops == remaining


def test_purchase_withdrawal_conflicts_with_quote_in_either_order():
    withdrawal = WithdrawProcurementOp(op="withdraw_procurement")
    quote = RequestQuoteOp(op="request_quote")
    for ops in ((withdrawal, quote), (quote, withdrawal)):
        plan = sanitize_and_order_ops(_proposal(*ops))
        assert plan.conflict_clarify and plan.conflict_reason == "withdrawal_with_quote"
        assert plan.ordered_write_ops == [] and plan.suppress_irreversible
        assert plan.requested_quote and plan.requested_withdraw
        assert plan.suppressed_irreversible_ops == list(ops)


@pytest.mark.parametrize(
    ("blocker", "action"),
    [
        (ConversationalOp(op="clarify_needed"), RequestQuoteOp(op="request_quote")),
        (ConversationalOp(op="out_of_scope"), RequestQuoteOp(op="request_quote")),
        (
            RouteOtherBusinessOp(op="route_other_business", business="onboarding"),
            WithdrawProcurementOp(op="withdraw_procurement"),
        ),
    ],
)
def test_unresolved_conversation_or_routing_suppresses_irreversible_actions(blocker, action):
    plan = sanitize_and_order_ops(_proposal(blocker, action))
    assert not plan.conflict_clarify and plan.suppress_irreversible
    assert plan.ordered_write_ops == []
    assert plan.suppressed_irreversible_ops == [action]
    assert [*plan.conversational_ops, *plan.routing_ops] == [blocker]


def test_stripped_chitchat_does_not_suppress_quote():
    quote = RequestQuoteOp(op="request_quote")
    plan = sanitize_and_order_ops(_proposal(ConversationalOp(op="chitchat"), quote))
    assert not plan.conversational_ops and not plan.suppress_irreversible
    assert plan.ordered_write_ops == [quote]


def test_null_lines_are_treated_as_absent_in_planner_and_reducer():
    draft = {"lines": None, "draft": {"lines": None}}
    add = AddLineOp(op="add_line", item_id="ci-seat", quantity=1)
    plan = sanitize_and_order_ops(_proposal(add), draft=draft)
    result = _reduce(draft, *plan.ordered_write_ops)
    assert result.draft["lines"][0]["line_id"] == "L1"
    assert draft["lines"] is None


def test_line_ambiguity_blocks_implicit_edits_even_before_appending():
    draft = {"lines": [{"line_id": "L1", "item_id": "ci-seat", "quantity": 2}]}
    updated = _reduce(
        draft,
        UpdateLineOp(op="update_line", quantity=7),
        AddLineOp(op="add_line", item_id="design-seat", quantity=1),
    )
    assert updated.ask_type == "line"
    assert [line["quantity"] for line in updated.draft["lines"]] == [2, 1]


def test_invalid_sku_and_unknown_people_do_not_enter_draft():
    draft = _reduce(
        None, AddLineOp(op="add_line", item_id="ci-seat", quantity=2, recipients=["Kim"])
    ).draft
    invalid = _reduce(
        draft,
        UpdateLineOp(op="update_line", new_item_id="invalid-seat", recipients=["Sam", "Unknown"]),
    )
    assert invalid.ask_type == "item" and invalid.invalid_item_id == "invalid-seat"
    assert invalid.draft["lines"][0]["item_id"] == "ci-seat"
    assert invalid.draft["lines"][0]["assignee_ids"] == ["emp"]
    pending = _reduce(draft, AddLineOp(op="add_line", item_id="invalid-seat", quantity=1))
    assert pending.pending_item_line_id == "L2" and pending.draft["lines"][1]["item_id"] is None


def test_legacy_saved_draft_gets_ids_without_rewriting_saved_form():
    saved = {"lines": [{"item_id": "ci-seat", "quantity": 3}]}
    legacy = {"draft": saved, "next_line_seq": 8}
    result = reduce_procurement_draft(
        legacy, [UpdateLineOp(op="update_line", quantity=2)], catalog={"ci-seat": {}}
    )
    assert result.draft["lines"][0]["line_id"] == "L8"
    assert result.draft["lines"][0]["quantity"] == 2
    assert result.draft["draft"] == saved == {"lines": [{"item_id": "ci-seat", "quantity": 3}]}


def test_withdrawn_draft_does_not_accept_edits():
    draft = {"intent": "withdrawn", "lines": [{"item_id": "ci-seat", "quantity": 2}]}
    result = _reduce(
        draft,
        AddLineOp(op="add_line", item_id="design-seat"),
        SetDraftMetaOp(op="set_draft_meta", budget_cents=0),
    )
    assert result.draft == draft and result.ask_type == "withdrawn"
    assert result.draft is not draft


class ProcurementDraftMachine(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.draft = {"lines": []}
        self.expected = {}
        self.high_water_mark = 0
        self.budget = None

    def apply(self, *ops):
        previous = self.draft
        snapshot = deepcopy(previous)
        plan = sanitize_and_order_ops(_proposal(*ops), draft=previous)
        result = _reduce(previous, *plan.ordered_write_ops)
        assert previous == snapshot
        self.draft = result.draft
        return result

    @rule(
        item=st.sampled_from([None, "ci-seat", "design-seat", "unknown-seat"]),
        quantity=st.integers(1, 30),
    )
    def add(self, item, quantity):
        result = self.apply(AddLineOp(op="add_line", item_id=item, quantity=quantity))
        self.high_water_mark += 1
        known_sku = item if item in {"ci-seat", "design-seat"} else None
        self.expected[f"L{self.high_water_mark}"] = (
            known_sku,
            quantity if quantity <= 10 else None,
            [],
        )
        pending = next((key for key, (sku, _, _) in self.expected.items() if sku is None), None)
        assert result.pending_item_line_id == pending
        if pending:
            assert result.ask_type == "item"
        elif quantity > 10:
            assert result.ask_type == "quantity"

    @precondition(lambda self: bool(self.expected))
    @rule(data=st.data(), quantity=st.one_of(st.none(), st.integers(1, 30)), append=st.booleans())
    def update(self, data, quantity, append):
        key = data.draw(st.sampled_from(tuple(self.expected)))
        item, old_quantity, previous_ids = self.expected[key]
        person = data.draw(st.sampled_from([None, "Kim", "Sam"]))
        self.apply(
            UpdateLineOp(
                op="update_line",
                target_line_id=key,
                quantity=quantity,
                recipients=[person] if person else None,
                recipients_mode=("append" if append else "replace") if person else None,
            )
        )
        expected_qty = old_quantity if quantity is None else quantity if quantity <= 10 else None
        ids = previous_ids
        if person:
            ids = list(dict.fromkeys([*(previous_ids if append else []), *_ASSIGNEES[person]]))
        self.expected[key] = (item, expected_qty, ids)

    @precondition(lambda self: bool(self.expected))
    @rule(data=st.data())
    def remove(self, data):
        key = data.draw(st.sampled_from(tuple(self.expected)))
        self.apply(RemoveLineOp(op="remove_line", target_line_id=key))
        del self.expected[key]

    @rule(budget=st.integers(0, 100_000_000))
    def set_budget(self, budget):
        self.apply(SetDraftMetaOp(op="set_draft_meta", budget_cents=budget))
        self.budget = budget

    @invariant()
    def exact_draft_projection(self):
        actual = [
            (line["line_id"], (line["item_id"], line["quantity"], line["assignee_ids"]))
            for line in self.draft["lines"]
        ]
        assert actual == list(self.expected.items())
        assert self.draft.get("next_line_seq", 1) == self.high_water_mark + 1
        assert self.draft.get("budget_cents") == self.budget
        assert bool(self.draft.get("quantity_pending")) == any(
            qty is None for _, qty, _ in self.expected.values()
        )


def test_procurement_draft_state_machine():
    # The constants cache is independent of the example database.
    set_hypothesis_home_dir(devnull)
    try:
        run_state_machine_as_test(
            ProcurementDraftMachine,
            settings=settings(
                max_examples=80, stateful_step_count=30, deadline=None, database=None
            ),
        )
    finally:
        set_hypothesis_home_dir(None)


@pytest.mark.parametrize(
    "utterance",
    [
        "先买后分配，采购2席 CI 并发席位",
        "先买后分配，采购2席未知超算软件，用于研发构建。",
    ],
)
def test_ground_line_adds_drops_unguessed_sku_on_cold_start(utterance):
    catalog = [
        {"item_id": "ci-seat", "name": "持续集成席位"},
        {"item_id": "code-seat", "name": "代码托管席位"},
    ]
    guessed = TurnProposal(
        schema_version=2,
        ops=[
            AddLineOp(op="add_line", item_id="ci-seat", quantity=2),
            SetDraftMetaOp(op="set_draft_meta", deferred_assignment=True),
        ],
    )
    grounded = ground_line_adds(guessed, utterance, {}, catalog)
    assert isinstance(grounded.ops[0], AddLineOp)
    assert grounded.ops[0].item_id is None
    assert grounded.ops[0].quantity == 2
    assert isinstance(grounded.ops[1], SetDraftMetaOp)
    assert grounded.ops[1].deferred_assignment is True

    updating = TurnProposal(
        schema_version=2,
        ops=[UpdateLineOp(op="update_line", target_line_id="L1", new_item_id="ci-seat")],
    )
    prior = {"lines": [{"line_id": "L1", "item_id": "code-seat"}]}
    assert ground_line_adds(updating, utterance, prior, catalog).ops == [
        ConversationalOp(op="clarify_needed")
    ]
