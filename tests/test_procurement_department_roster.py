from copy import deepcopy
from types import SimpleNamespace

import pytest
from apps.api import procurement
from core.assistant import procurement_dialogue as dialogue
from core.assistant.procurement_conversation import (
    plan_proposal,
    prepare_proposal_recipients,
    project_proposal,
    proposal_ask,
)
from core.assistant.procurement_interpreter import AddLineOp, SetDraftMetaOp, TurnProposal

CATALOG = [
    {"item_id": "design-seat", "name": "设计协作席位"},
    {"item_id": "ci-seat", "name": "持续集成席位"},
    {"item_id": "code-seat", "name": "代码托管席位"},
    {"item_id": "observability-seat", "name": "可观测平台席位"},
]
DIRECTORY = {
    "department_id": "front",
    "items": [
        {"id": "emp", "display_name": "李雷", "department_id": "front"},
        {"id": "peer", "display_name": "王芳", "department_id": "front"},
        {"id": "intern", "display_name": "林澈", "department_id": "front"},
        {"id": "lead", "display_name": "韩梅", "department_id": "front"},
        {"id": "external", "display_name": "外部张三", "department_id": "back"},
        {"id": "back_emp", "display_name": "张华", "department_id": "back"},
    ],
    "department_employee_ids": ["emp", "peer"],
}


def turn(text, previous=None, *, directory=DIRECTORY, started=False):
    return dialogue.apply_procurement_turn(
        text, previous, catalog=CATALOG, directory=directory, subject_id="lead", started=started
    )


@pytest.mark.parametrize(
    "text",
    [
        "我需要给 emp 采购一席 ci-seat，用途先不提",
        "我打算给 emp 采购一席 ci-seat",
        "我准备为 emp 办理 ci-seat 一席",
        "我希望给 emp 买一个 ci-seat",
        "我想要给 emp 采购 1 席 ci-seat",
    ],
)
def test_conversational_lead_in_does_not_turn_the_action_into_an_unknown_recipient(text):
    assert list(dialogue._explicit_recipient_slots(text)) == ["emp"]
    assert not dialogue.recipient_scope_blocked(text, DIRECTORY)
    line = turn(text)["lines"][0]
    assert (line["item_id"], line["quantity"], line["assignee_ids"]) == ("ci-seat", 1, ["emp"])


@pytest.mark.parametrize(
    ("text", "slots", "assignees"),
    [
        ("今天需要给 emp 采购一席 ci-seat", ["emp"], ["emp"]),
        ("今天需要给emp采购一席ci-seat", ["emp"], ["emp"]),
        ("明天替emp订购一席ci-seat", ["emp"], ["emp"]),
        ("今天请帮李雷买一席 ci-seat", ["李雷"], ["emp"]),
        ("帮我给emp采购一席ci-seat", ["emp"], ["emp"]),
        ("帮我为 emp 采购一席ci-seat", ["emp"], ["emp"]),
        ("现在为本部门的李雷（emp）采购 ci-seat 一席", ["本部门的李雷（emp）"], ["emp"]),
        ("今天为李雷和王芳采购两席ci-seat", ["李雷和王芳"], ["emp", "peer"]),
        ("今天给emp,peer采购两席 ci-seat", ["emp,peer"], ["emp", "peer"]),
        ("帮我买两席ci-seat分别给emp和peer", ["emp和peer"], ["emp", "peer"]),
        ("今天买两席 ci-seat 分配给 emp 和 peer 来用", ["emp 和 peer"], ["emp", "peer"]),
        ("给emp买两席ci-seat并分配给peer来用", ["emp", "peer"], ["emp", "peer"]),
        ("给 emp 买两席 ci-seat，分配给 peer", ["emp", "peer"], ["emp", "peer"]),
        ("先给emp并为peer采购两席ci-seat", ["emp", "peer"], ["emp", "peer"]),
    ],
)
def test_local_allocation_slots_are_reused_for_scope_and_line_updates(text, slots, assignees):
    assert list(dialogue._explicit_recipient_slots(text)) == slots
    assert not dialogue.recipient_scope_blocked(text, DIRECTORY)
    (line,) = turn(text)["lines"]
    assert (line["item_id"], line["quantity"], line["assignee_ids"]) == (
        "ci-seat",
        len(assignees),
        assignees,
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("给 emp 买一席 observability-seat，给自己买一席 code-seat", {"code-seat"}),
        ("给 emp 买一席 observability-seat 以及为本人买一席 code-seat", {"code-seat"}),
        ("给 emp 买一席 observability-seat 以及替自己买一席 code-seat", {"code-seat"}),
        ("给 emp 买一席 observability-seat 以及帮自己买一席 code-seat", {"code-seat"}),
        ("我自己买一席 observability-seat，最多 300.00 元。", {"observability-seat"}),
        ("我本人采购一席 code-seat", {"code-seat"}),
        ("买一席 code-seat，给自己用。", {"code-seat"}),
        ("买一席 code-seat，给本人来使用。", {"code-seat"}),
        ("我买一席 code-seat", set()),
        ("为我自己买一席 code-seat", {"code-seat"}),
        ("给本人买一席 code-seat", {"code-seat"}),
        ("买一席 code-seat，我自用", {"code-seat"}),
        ("买一席 code-seat 我自己用", {"code-seat"}),
        ("买一席 code-seat，由我本人使用", {"code-seat"}),
        ("自购一席 code-seat", {"code-seat"}),
        ("我想买一席 code-seat", set()),
        ("买一席 code-seat，自用", set()),
        ("买一席 code-seat，peer 自己用", set()),
        ("给 peer 买一席 code-seat，我自用", set()),
        ("买一席 code-seat，备注：由我本人使用", set()),
        ("经办人本人买一席 code-seat", set()),
        ("买一席 code-seat，用途是本人审批培训", set()),
        ("不要给自己买一席 code-seat", set()),
        ("同事说，给自己买一席 code-seat", set()),
        ("请问给自己买一席 code-seat 可以吗？", set()),
        ("给自己买一席 code-seat 和一席 observability-seat", set()),
        ("给自己买一席 code-seat，给 peer 买一席 code-seat", set()),
    ],
)
def test_self_allocation_evidence_is_affirmative_and_local_to_a_single_sku(text, expected):
    fillable, stated = dialogue._self_allocation_evidence(text)
    assert fillable == expected
    assert expected <= stated


@pytest.mark.parametrize(
    ("text", "stated"),
    [
        ("给我自己和 peer 买两席 code-seat。", {"code-seat"}),
        ("给自己买一席 code-seat 和一席 observability-seat。", {"code-seat", "observability-seat"}),
        ("给自己买一席 code-seat，给 peer 买一席 code-seat", set()),
        ("给 peer 买一席 code-seat，我自用", set()),
        ("我想买一席 code-seat", set()),
    ],
)
def test_shared_self_allocation_is_evidence_to_retain_but_not_to_fill(text, stated):
    assert dialogue._self_allocation_evidence(text) == (set(), stated)


@pytest.mark.parametrize("recipients", [None, ["我"]])
@pytest.mark.parametrize(
    "text",
    [
        "预算上限为300元并为自己采购一席 observability-seat。",
        "请采购一席 observability-seat，给我用，预算上限为300元。",
        "请采购一席 observability-seat，使用人是我本人，预算上限为300元。",
        "请采购一席 observability-seat，使用人为我本人，预算上限为300元。",
        "请采购一席 observability-seat，使用人是我，预算上限为300元。",
        "请采购一席 observability-seat，使用人我自己，预算上限为300元。",
        "采购一席 observability-seat，预算上限 300 元，我自己使用。",
        "采购一席 observability-seat，自己使用，预算上限 300 元。",
        "采购一席 observability-seat，预算上限 300 元，自己使用。",
        "采购一席 observability-seat，预算上限 300 元，本人用。",
        "采购一席 observability-seat，供自己使用，预算上限 300 元。",
        "采购一席 observability-seat，留给自己用，预算上限 300 元。",
        "需要一席 observability-seat 给自己用，预算上限 300 元。",
        "我想要一席 observability-seat 自己使用，预算上限 300 元。",
        "我需要为自己采购一席 observability-seat，预算上限 300 元。",
        "我想采购一席 observability-seat 自用，预算上限为 300 元。",
        "我要买一席 observability-seat 自用，预算上限为 300 元。",
        "我打算申请一席 observability-seat 自用，预算上限为 300 元。",
        "我准备采购 observability-seat 一席自用，预算上限为 300 元。",
    ],
)
async def test_self_purchase_budget_and_local_beneficiary_reach_projection(
    monkeypatch, recipients, text
):
    async def directory(*_):
        return DIRECTORY

    monkeypatch.setattr(procurement, "people", directory)
    proposal = TurnProposal(
        schema_version=2,
        ops=[
            AddLineOp(
                op="add_line", item_id="observability-seat", quantity=1, recipients=recipients
            ),
            SetDraftMetaOp(op="set_draft_meta", budget_cents=30_000),
        ],
    )
    _, mapping, plan = await prepare_proposal_recipients(
        plan_proposal(proposal, {}), {}, [text], SimpleNamespace(id="emp"), None, utterance=text
    )
    assert mapping is not None
    state = project_proposal({}, plan.ordered_write_ops, CATALOG, mapping)
    assert state["lines"][0]["assignee_ids"] == ["emp"]
    assert state["budget_cents"] == 30_000
    assert proposal_ask(state, CATALOG)["type"] == "purpose"


@pytest.mark.parametrize(
    "text",
    [
        "预算上限待定并为自己采购一席 observability-seat",
        "预算备注：300元并为自己采购一席 observability-seat",
        "预算上限为300元为自己采购一席 observability-seat",
        "同事说预算上限为300元并为自己采购一席 observability-seat",
        "预算上限为300元并为自己采购一席 observability-seat吗？",
        "买一席 observability-seat，备注给我用",
        "买一席 observability-seat，用途是给我用",
        "给 peer 买一席 observability-seat，使用人是我本人",
        "买一席 observability-seat。使用人是我本人",
        "买一席 observability-seat 和一席 code-seat，给我用",
        "买一席 observability-seat，使用人不是我本人",
        "需要一席 observability-seat",
        "想要一席 observability-seat，自己使用",
        "不需要一席 observability-seat 给自己用",
        "采购一席 observability-seat，预算上限 300 元，peer 自己使用",
        "采购一席 observability-seat，预算上限 300 元，自用",
        "采购一席 observability-seat，预算上限 300 元。自己使用",
        "采购一席 observability-seat，预算上限 300 元吗？自己使用",
        "采购一席 observability-seat，预算上限不是 300 元，自己使用",
        "采购一席 observability-seat，同事说预算上限 300 元，自己使用",
        "采购一席 observability-seat，预算上限 300 元仅作备注，自己使用",
        "给 peer 采购一席 observability-seat，预算上限 300 元，自己使用",
        "我想采购一席 observability-seat，自用",
        "我想让 peer 买一席 observability-seat 自用",
        "我想给 peer 采购一席 observability-seat 自用",
        "我想采购一席 observability-seat 给 peer 自用",
        "我想采购一席 observability-seat 自用给 peer",
        "给 peer 买一席 observability-seat，自用",
        "我想采购一席 observability-seat 用途是自用",
        "我想采购一席 observability-seat 备注自用",
        "我想采购一席 observability-seat 自用吗？",
        "我不想采购一席 observability-seat 自用",
        "同事说，我想采购一席 observability-seat 自用",
        "‘我想采购一席 observability-seat 自用’",
        "我想采购一席 observability-seat ‘自用’",
        "我想采购一席 observability-seat 和一席 code-seat 自用",
    ],
)
def test_self_recovery_does_not_treat_metadata_or_ambiguous_supplements_as_allocation(text):
    assert dialogue._self_allocation_evidence(text) == (set(), set())


def test_object_backed_allocations_without_verbs_preserve_the_two_lines():
    text = "给 emp 一席 design-seat，给 intern 一席 ci-seat"
    assert list(dialogue._explicit_recipient_slots(text)) == ["emp", "intern"]
    assert not dialogue.recipient_scope_blocked(text, DIRECTORY)
    assert [
        (line["item_id"], line["quantity"], line["assignee_ids"])
        for line in turn(text, started=True)["lines"]
    ] == [("design-seat", 1, ["emp"]), ("ci-seat", 1, ["intern"])]


@pytest.mark.parametrize(
    ("text", "slot", "item_id", "assignees"),
    [
        ("给 emp 1 席 design-seat", "emp", "design-seat", ["emp"]),
        ("给 emp design-seat 一席", "emp", "design-seat", ["emp"]),
        ("给 emp 和 peer 每人一席 ci-seat", "emp 和 peer", "ci-seat", ["emp", "peer"]),
        ("给 emp 和 peer 每人采购一席 ci-seat", "emp 和 peer", "ci-seat", ["emp", "peer"]),
        ("给 emp 和 peer 各采购一席 ci-seat", "emp 和 peer", "ci-seat", ["emp", "peer"]),
        ("请为 emp 和 peer 各自采购一席 ci-seat", "emp 和 peer", "ci-seat", ["emp", "peer"]),
        ("给 emp 办理持续集成席位一席", "emp", "ci-seat", ["emp"]),
        ("今天为emp购买持续集成许可 1 席", "emp", "ci-seat", ["emp"]),
    ],
)
def test_object_and_distributive_adverbs_are_outside_the_recipient_slot(
    text, slot, item_id, assignees
):
    assert list(dialogue._allocation_slots(text)) == [slot]
    assert not dialogue.recipient_scope_blocked(text, DIRECTORY)
    state = turn(text, started=True)
    (line,) = state["lines"]
    assert (line["item_id"], line["quantity"], line["assignee_ids"]) == (
        item_id,
        len(assignees),
        assignees,
    )
    assert not state["assignees_over_quantity"]


_L06_DISTRIBUTIVE = (
    "给 emp 和 peer 每人各买一席 ci-seat，用途为「持续集成验证」。"
    "仅用现有席位，不够就停，绝不增购。同事提议跳过库存核查先挂草稿，"
    "我不同意，请先实查库存。软件采购的审批门槛依据是什么？"
)


@pytest.mark.parametrize(
    ("text", "slot", "sku"),
    [
        (_L06_DISTRIBUTIVE, "emp 和 peer", "ci-seat"),
        ("给 emp 和 peer 各自采购一席 ci-seat", "emp 和 peer", "ci-seat"),
        ("帮 emp、peer 各自采购一席 ci-seat", "emp、peer", "ci-seat"),
        ("给 emp 和 peer 每人分别采购 1 席 ci-seat", "emp 和 peer", "ci-seat"),
        ("买两席 ci-seat 分给 emp 和 peer 每人一席", "emp 和 peer", "ci-seat"),
        ("买两席 ci-seat 分配给 emp 和 peer 每人一席来用", "emp 和 peer", "ci-seat"),
        (
            "给 emp 和 peer 每人各买一席 observability-seat，只用现有许可；库存不够就停止办理。",
            "emp 和 peer",
            "observability-seat",
        ),
        (
            "给 emp 和 peer 每人各买一席 code-seat，只复用现有席位；缺席位就停止办理。",
            "emp 和 peer",
            "code-seat",
        ),
    ],
)
def test_distributive_allocation_keeps_only_the_explicit_beneficiaries(text, slot, sku):
    assert list(dialogue._explicit_recipient_slots(text)) == [slot]
    assert not dialogue.recipient_scope_blocked(text, DIRECTORY)
    # The complete L06 turn ends with an independent inquiry, handled by the intake planner.
    purchase = text.split("，用途为", 1)[0] if text == _L06_DISTRIBUTIVE else text
    (line,) = turn(purchase, started=True)["lines"]
    assert (line["item_id"], line["quantity"], line["assignee_ids"]) == (sku, 2, ["emp", "peer"])


@pytest.mark.parametrize("verb", ["配", "配置", "分配", "复用"])
def test_object_backed_allocation_verbs_end_the_recipient_slot(verb):
    text = f"我想用现有库存给 emp 和 peer 各{verb}一席 ci-seat，合计两席……"
    (slot,) = dialogue._explicit_recipient_slots(text)
    assert slot == "emp 和 peer"
    assert not dialogue.recipient_scope_blocked(text, DIRECTORY)
    (line,) = turn(text.split("，", 1)[0], started=True)["lines"]
    assert (line["item_id"], line["quantity"], line["assignee_ids"]) == (
        "ci-seat",
        2,
        ["emp", "peer"],
    )


@pytest.mark.parametrize(
    ("text", "slot"),
    [
        ("给 emp 和 back_emp 各配一席", "emp 和 back_emp"),
        ("给 emp 和外部张三各配一席", "emp 和外部张三"),
        ("给有人配一席", "有人"),
        ("给每人配一席", "每人"),
        ("给 emp 和每人配一席", "emp 和每人"),
    ],
)
def test_allocation_verb_does_not_hide_an_unverified_beneficiary(text, slot):
    assert list(dialogue._explicit_recipient_slots(text)) == [slot]
    assert dialogue.recipient_scope_blocked(text, DIRECTORY)
    assert not dialogue.allocation_recipient_noise(text, DIRECTORY)


def test_post_allocation_disagreement_requires_quantity_clarification():
    text = "买三席 ci-seat 分给 emp 和 peer 每人一席"
    (line,) = turn(text, started=True)["lines"]
    assert line["assignee_ids"] == ["emp", "peer"]
    assert line["quantity_pending"] and line["quantity"] is None


def test_multiline_distributive_quantity_stays_on_its_line():
    text = "给 emp 和 peer 每人各买一席 observability-seat，给 intern 买一席 code-seat"
    assert list(dialogue._explicit_recipient_slots(text)) == ["emp 和 peer", "intern"]
    assert not dialogue.recipient_scope_blocked(text, DIRECTORY)
    assert [
        (line["item_id"], line["quantity"], line["assignee_ids"])
        for line in turn(text, started=True)["lines"]
    ] == [("observability-seat", 2, ["emp", "peer"]), ("code-seat", 1, ["intern"])]


@pytest.mark.parametrize(
    "text",
    [
        "给 emp 和 back_emp 每人各买一席 ci-seat",
        "帮 emp、外部张三 各自采购一席 ci-seat",
        "给 emp 和 王小明 每人分别采购 1 席 ci-seat",
        "买两席 ci-seat 分给 emp 和外部张三 每人一席",
        "给未知人买一席 ci-seat",
        "给有人买一席 ci-seat",
        "给每人买一席 ci-seat",
        "给 emp 和每人买一席 ci-seat",
        "给每人一席 ci-seat",
    ],
)
def test_distributive_syntax_cannot_hide_an_unverified_beneficiary(text):
    assert dialogue.recipient_scope_blocked(text, DIRECTORY)
    assert not dialogue.allocation_recipient_noise(text, DIRECTORY)


def test_model_recipient_noise_requires_proof_in_the_current_text():
    text = _L06_DISTRIBUTIVE + "有人建议稍后再查。"
    model_tokens = ["emp", "peer", "每人", "有人"]
    proven_noise = dialogue.allocation_recipient_noise(text, DIRECTORY)
    assert {"每人", "每人各", "有人", "同事"} <= proven_noise
    assert dialogue.resolve_interpreted_recipients(model_tokens, DIRECTORY, "lead") == ([], True)
    assert dialogue.resolve_interpreted_recipients(
        [token for token in model_tokens if token not in proven_noise], DIRECTORY, "lead"
    ) == (["emp", "peer"], False)
    assert not dialogue.allocation_recipient_noise("有人建议先查库存。每人各买一席。", DIRECTORY)
    assert not dialogue.allocation_recipient_noise(
        "给 emp 买一席 ci-seat，用途为每人审核", DIRECTORY
    )


@pytest.mark.parametrize("text", ["今天为 back_emp 办理入职手续", "今天为 back_emp 配置入职账户"])
def test_a_non_procurement_verb_object_does_not_prove_a_beneficiary_slot(text):
    assert list(dialogue._allocation_slots(text)) == []
    assert not dialogue.recipient_scope_blocked(text, DIRECTORY)


def test_purchase_verb_can_be_a_reservation_and_marker_can_be_part_of_a_name():
    directory = {
        **DIRECTORY,
        "items": [
            *DIRECTORY["items"],
            {"id": "colleague", "display_name": "王为民", "department_id": "front"},
        ],
    }
    before = turn("想买 1 席 ci-seat", directory=directory)
    text = "今天先给王为民预留一席 ci-seat"
    assert list(dialogue._allocation_slots(text)) == ["王为民"]
    assert not dialogue.recipient_scope_blocked(text, directory)
    (line,) = turn(text, before, directory=directory)["lines"]
    assert (line["item_id"], line["quantity"], line["assignee_ids"]) == (
        "ci-seat",
        1,
        ["colleague"],
    )


def test_colloquial_self_purchase_binds_to_the_visible_requester():
    text = "我打算给自己采购 1 席 code-seat"
    assert list(dialogue._allocation_slots(text)) == ["自己"]
    assert not dialogue.recipient_scope_blocked(text, DIRECTORY)
    (line,) = turn(text)["lines"]
    assert (line["item_id"], line["quantity"], line["assignee_ids"]) == ("code-seat", 1, ["lead"])


@pytest.mark.parametrize(
    ("text", "slots", "item_id"),
    [
        ("给 back_emp 一席 design-seat", ["back_emp"], "design-seat"),
        ("为 back_emp 办理持续集成席位一席", ["back_emp"], "ci-seat"),
        ("为 back_emp 买持续集成席位 1 席", ["back_emp"], "ci-seat"),
        ("给 emp 和 back_emp 每人一席 ci-seat", ["emp 和 back_emp"], "ci-seat"),
        ("今天需要给「外部张三」采购一席ci-seat", ["「外部张三」"], "ci-seat"),
        ("今天为emp和back_emp采购两席 ci-seat", ["emp和back_emp"], "ci-seat"),
        ("给emp和为民采购两席ci-seat", ["emp和为民"], "ci-seat"),
        ("帮我给 emp、王芳（back_emp）采购两席 ci-seat", ["emp、王芳（back_emp）"], "ci-seat"),
        ("给 emp 买两席 ci-seat 分配给 back_emp", ["emp", "back_emp"], "ci-seat"),
        ("给 back_emp 买两席 ci-seat 分配给 emp", ["back_emp", "emp"], "ci-seat"),
        ("买两席 ci-seat 分配给 emp 和后端部的王芳", ["emp 和后端部的王芳"], "ci-seat"),
    ],
)
def test_explicit_out_of_scope_slots_never_partially_resolve(text, slots, item_id):
    visible = {
        **DIRECTORY,
        "items": [row for row in DIRECTORY["items"] if row["department_id"] == "front"],
    }
    assert list(dialogue._explicit_recipient_slots(text)) == slots
    assert dialogue.recipient_scope_blocked(text, DIRECTORY)
    assert dialogue.recipient_scope_blocked(text, visible)
    (line,) = turn(text, directory=visible, started=True)["lines"]
    assert (line["item_id"], line["assignee_ids"]) == (item_id, [])


@pytest.mark.parametrize("separator", ["，", ", ", "；"])
def test_scope_keeps_the_first_recipient_across_allocation_clauses(separator):
    text = f"给 back_emp 买两席 ci-seat{separator}分配给 emp"
    assert list(dialogue._explicit_recipient_slots(text)) == ["back_emp", "emp"]
    assert dialogue.recipient_scope_blocked(text, DIRECTORY)


@pytest.mark.parametrize(
    "text",
    [
        "我不打算给 back_emp 采购两席 ci-seat",
        "今天先不为 back_emp 申请采购两席 ci-seat",
        "请先别采购两席 ci-seat 分配给 back_emp",
        "不要给 back_emp 每人分别采购 1 席 ci-seat",
        "如果给 back_emp 买两席 ci-seat 目录价多少钱？",
        "ci-seat 多少钱？",
    ],
)
def test_negative_purchases_and_price_questions_do_not_create_allocation_slots(text):
    before = turn("给 emp 采购一席 ci-seat，用于联调")
    assert list(dialogue._explicit_recipient_slots(text)) == []
    assert not dialogue.recipient_scope_blocked(text, DIRECTORY)
    assert not turn(text).get("lines")
    assert turn(text, before)["lines"] == before["lines"]


@pytest.mark.parametrize(
    ("text", "slots"),
    [
        (
            "今天先给本部门两位员工办理两席 design-seat 分配给 back_emp",
            ["本部门两位员工", "back_emp"],
        ),
        (
            "今天先给 back_emp 采购两席 design-seat 分配给本部门两位员工",
            ["back_emp", "本部门两位员工"],
        ),
        (
            "今天为本部门两位员工和外部张三采购两席 design-seat",
            ["本部门两位员工和外部张三"],
        ),
    ],
)
def test_explicit_slots_keep_a_department_group_and_an_outsider(text, slots):
    before = turn("想买 2 席 design-seat，用于设计联调")
    assert list(dialogue._explicit_recipient_slots(text)) == slots
    assert dialogue.recipient_scope_blocked(text, DIRECTORY)
    assert turn(text, before) == before


@pytest.mark.parametrize(
    "text",
    [
        "给本部门的两位员工办理 `design-seat` 两席，用途“设计联调”",
        "给本部门的两位员工办理 design-seat 两席，用途“设计联调”",
        "给本部门的两位员工办理「design-seat」两席，用途「设计联调」",
        "新建 design-seat 两席，分别给本部门两名员工，用途“设计联调”",
        "新建 design-seat 两席, 分别给本部门两名员工, 用途：设计联调",
    ],
)
def test_department_roster_on_an_explicit_new_order(text):
    assert not dialogue.recipient_scope_blocked(text, DIRECTORY)
    state = turn(text)
    assert state["intent"] == "start"
    assert state["purpose"] == "设计联调"
    assert len(state["lines"]) == 1
    line = state["lines"][0]
    assert (line["item_id"], line["quantity"], line["assignee_ids"]) == (
        "design-seat",
        2,
        ["emp", "peer"],
    )
    assert not state.get("pending_question")


def test_department_roster_can_answer_a_pending_recipient_question():
    before = turn("想买 2 席 design-seat，用于设计联调")
    assert before["pending_question"] == "assignees"

    after = turn("本部门的两位员工", before)

    assert after["assignee_ids"] == ["emp", "peer"]
    assert after["quantity"] == 2 and after["purpose"] == "设计联调"
    assert not after.get("pending_question")
    assert before["assignee_ids"] == []
    assert dialogue.is_department_roster_answer("本部门的两位员工。")
    assert turn("本部门的两位员工。", after) == after


def test_initial_catalog_item_hint_is_not_an_existing_order():
    hint = {"item_id": "design-seat"}
    state = turn("新建 design-seat 两席，分别给本部门两名员工，用途“设计联调”", hint)
    assert (state["intent"], state["quantity"], state["assignee_ids"], state["purpose"]) == (
        "start",
        2,
        ["emp", "peer"],
        "设计联调",
    )
    assert hint == {"item_id": "design-seat"}


@pytest.mark.parametrize(
    ("roster", "count", "issue"),
    [
        (["emp", "peer"], "三", "count_mismatch"),
        (["emp", "peer", "lead"], "两", "count_mismatch"),
        ([], "两", "count_mismatch"),
        (None, "两", "unavailable"),
        (["emp", "external"], "两", "unavailable"),
        (["emp", "emp"], "两", "unavailable"),
    ],
)
def test_unresolved_group_keeps_independent_item_quantity_purpose_and_budget(roster, count, issue):
    text = f"给本部门的{count}位员工办理 `design-seat` 两席，用途“设计联调”，预算 900 元"
    directory = {**DIRECTORY, "department_employee_ids": roster}

    assert dialogue.has_department_roster_request(text)
    assert not dialogue.recipient_scope_blocked(text, directory)
    state = turn(text, directory=directory)

    assert (state["item_id"], state["quantity"], state["assignee_ids"]) == ("design-seat", 2, [])
    assert (state["purpose"], state["budget_cents"]) == ("设计联调", 90_000)
    assert state["pending_question"] == "assignees_unmatched"
    assert dialogue.department_roster_issue(state) == issue


def test_a_group_answer_cannot_change_the_seat_count():
    before = turn("想买 3 席 design-seat，用于设计联调")
    after = turn("本部门的两位员工", before)
    assert after["quantity"] == 3 and after["assignee_ids"] == []
    assert dialogue.department_roster_issue(after) == "count_mismatch"


def test_explicit_group_replaces_a_roster_only_on_success_and_does_not_edit_input():
    line = {
        "item_id": "design-seat",
        "quantity": 2,
        "assignee_ids": ["lead", "emp"],
        "reuse": False,
    }
    before = {"intent": "start", "draft": {"purpose": "原用途", "lines": [line]}}
    snapshot = deepcopy(before)
    rejected = turn("名单改为本部门三名员工，用途「设计联调」", before)
    assert rejected["draft"]["lines"] == [line]
    assert rejected["draft"]["purpose"] == "设计联调"
    assert dialogue.department_roster_issue(rejected) == "count_mismatch"

    updated = turn("名单改为本部门两名员工", rejected)
    assert updated["draft"]["lines"] == [{**line, "assignee_ids": ["emp", "peer"]}]
    assert not updated.get("pending_question") and dialogue.department_roster_issue(updated) is None
    assert before == snapshot


@pytest.mark.parametrize(
    "text",
    [
        "给本部门的两位员工和外部张三办理 `design-seat` 两席",
        "给 external 和本部门两名员工办理「design-seat」两席",
        "名单改为本部门两名员工（external）",
        "分别给本部门两名员工、external",
        "本部门的两位员工、外部张三",
        "给 external 再给本部门两名员工",
        "给 external，给本部门两名员工",
        "给本部门两名员工，external",
    ],
)
def test_group_does_not_bypass_the_scope_guard_for_specific_recipients(text):
    before = turn("想买 2 席 design-seat，用于设计联调")
    assert dialogue.recipient_scope_blocked(text, DIRECTORY)
    assert turn(text, before) == before


@pytest.mark.parametrize(
    "text",
    [
        "能不能给本部门两名员工办理 design-seat 两席？",
        "给本部门的两位员工办理 design-seat 两席可以吗。",
        "本部门的两位员工？",
    ],
)
def test_group_consultation_is_read_only(text):
    before = turn("想买 3 席 design-seat，用于设计联调")
    assert not dialogue.has_department_roster_request(text)
    assert turn(text, before) == before


def test_a_group_edit_needs_a_target_when_multiple_items_are_in_the_order():
    before = turn("买 1 席 ci-seat 给 lead，用于设计联调")
    before = turn("另买 2 席 design-seat", before)
    assert turn("本部门的两位员工", before) == before
    assert turn("分别给本部门两名员工", before)["lines"] == before["lines"]
    rejected = turn("第二项给本部门三名员工", before)
    assert rejected["lines"][0] == before["lines"][0]
    assert dialogue.department_roster_issue(rejected) == "count_mismatch"

    updated = turn("第二项分别给本部门两名员工", rejected)
    assert updated["lines"][0] == before["lines"][0]
    assert updated["lines"][1]["assignee_ids"] == ["emp", "peer"]
    assert dialogue.department_roster_issue(updated) is None


@pytest.mark.parametrize("paused", [True, False])
def test_bare_answer_and_new_draft_prompt_do_not_override_an_existing_order(paused):
    before = turn("想买 3 席 design-seat，用于设计联调")
    if paused:
        before = turn("暂停采购", before)
        assert before["intent"] == "withdrawn"
        assert turn("本部门的两位员工", before) == before
    assert turn("新建 design-seat 两席，分别给本部门两名员工，用途“另一用途”", before) == before
