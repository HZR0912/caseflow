from copy import deepcopy

import pytest
from core.assistant import procurement_dialogue
from core.assistant.procurement_draft import require_budget
from core.assistant.procurement_goal import require_resolved
from core.errors import ApprovalError

CATALOG = [
    {"item_id": "code-seat", "name": "代码托管席位"},
    {"item_id": "ci-seat", "name": "持续集成席位"},
]
DIRECTORY = {
    "department_id": "front",
    "items": [
        {"id": "hr", "display_name": "韩梅", "department_id": "front"},
        {"id": "emp", "display_name": "李雷", "department_id": "front"},
        {"id": "peer", "display_name": "王芳", "department_id": "front"},
        {"id": "lead", "department_id": "front"},
        {"id": "other", "department_id": "back"},
    ],
}


def turn(text, state=None, *, started=False):
    return procurement_dialogue.apply_procurement_turn(
        text, state, catalog=CATALOG, directory=DIRECTORY, subject_id="lead", started=started
    )


def saved_state():
    return {
        "intent": "start",
        "purpose": "构建",
        "draft": {
            "purpose": "构建",
            "exception_reason": "原说明",
            "revision_of": "",
            "lines": [
                {"item_id": "ci-seat", "quantity": 2, "assignee_ids": ["hr", "emp"], "reuse": True}
            ],
        },
    }


def test_adding_a_different_sku_preserves_the_existing_saved_line():
    before = saved_state()
    snapshot = deepcopy(before)
    after = turn("顺便再加 1 席代码托管席位给 lead", before)

    assert before == snapshot
    assert [line["item_id"] for line in after["lines"]] == ["ci-seat", "code-seat"]
    assert [line["quantity"] for line in after["lines"]] == [2, 1]
    assert "item_id" not in after and "quantity" not in after
    assert after["draft"]["lines"] == [
        snapshot["draft"]["lines"][0],
        {"item_id": "code-seat", "quantity": 1, "assignee_ids": ["lead"], "reuse": False},
    ]
    assert after["draft"]["exception_reason"] == "原说明"


def test_inquiry_is_read_only_even_if_it_mentions_another_sku():
    before = saved_state()
    assert procurement_dialogue.is_procurement_question("代码托管席位多少钱？")
    assert turn("代码托管席位多少钱？", before) == before
    assert turn("持续集成席位多少钱？", started=True) == {}


def test_pause_and_inquiry_revoke_authorization_but_keep_draft():
    before = saved_state()
    text = "先别买了，暂缓办理；代码托管席位多少钱？"
    assert not procurement_dialogue.is_procurement_question(text)
    after = turn(text, before)

    assert after["intent"] == "withdrawn"
    assert after["draft"] == before["draft"]
    with pytest.raises(ApprovalError) as exc:
        require_resolved(after)
    assert exc.value.detail == "assistant_procurement_intent_withdrawn"
    assert turn("多少钱？", after) == after
    resumed = turn("继续办理采购", after)
    assert resumed["intent"] == "start"
    assert resumed["draft"] == before["draft"]


def test_line_edits_scope_quantity_roster_and_pronouns_to_the_named_line():
    state = turn("另买 1 席 code-seat，给王芳用", saved_state())
    state = turn("第一项把 hr 换成 lead，第二项把她换成韩梅", state)
    assert [line["assignee_ids"] for line in state["lines"]] == [["lead", "emp"], ["hr"]]

    state = turn("持续集成席位去掉李雷，改成 1 席；代码托管席位加上 emp，改成 2 席", state)
    assert [line["quantity"] for line in state["lines"]] == [1, 2]
    assert [line["assignee_ids"] for line in state["draft"]["lines"]] == [["lead"], ["hr", "emp"]]


def test_explicit_sku_replacement_keeps_roster_but_not_sku_specific_authorizations():
    state = {**saved_state(), "topup": "fixed", "topup_limit": 1}
    after = turn("不要持续集成席位了，换成代码托管席位", state)
    assert (after["item_id"], after["quantity"], after["assignee_ids"]) == (
        "code-seat",
        2,
        ["hr", "emp"],
    )
    assert after["topup"] == "none" and after["topup_limit"] is None
    assert after["draft"]["lines"][0]["reuse"] is False


def test_unresolved_quantity_and_overfull_roster_block_using_the_saved_draft():
    before = saved_state()
    state = turn("把数量改成 11 席", before)
    assert state["quantity_pending"] and state["ask"]["type"] == "quantity"
    assert state["draft"] == before["draft"]
    state = turn("改成两三个", state)
    assert state["quantity_pending"] and state["draft"] == before["draft"]
    state = turn("一", state)
    assert state["quantity"] == 1 and state["ask"]["type"] == "assignees"
    assert state["assignee_ids"] == ["hr", "emp"]
    assert state["draft"] == before["draft"]
    with pytest.raises(ApprovalError, match="assistant_procurement_assignees_pending"):
        require_resolved(state)
    state = turn("去掉 emp", state)
    assert state["ask"] is None
    assert state["draft"]["lines"][0]["quantity"] == 1
    assert state["draft"]["lines"][0]["assignee_ids"] == ["hr"]


@pytest.mark.parametrize("answer", ["研发环境构建", "用途是用于研发环境构建"])
def test_cold_start_named_roster_then_purpose_answer_without_creating_a_draft(answer):
    state = turn("我要办理两席持续集成席位，使用人是：hr, emp")
    assert (state["intent"], state["item_id"], state["quantity"], state["assignee_ids"]) == (
        "start",
        "ci-seat",
        2,
        ["hr", "emp"],
    )
    assert state["ask"] is None and state["pending_question"] == "purpose"
    state = turn(answer, state)
    assert state["purpose"] == "研发环境构建"
    assert not state.get("pending_question") and "draft" not in state


@pytest.mark.parametrize(
    ("text", "purpose"),
    [
        ("给 emp 和 peer 每人各买一席 ci-seat，用途为持续集成验证。", "持续集成验证"),
        ("用途为「持续集成验证」", "持续集成验证"),
        ("用于持续集成验证", "持续集成验证"),
        ("用来做单元测试环境搭建", "做单元测试环境搭建"),
        ("用途是用于‘ 研发环境构建 ’，预算上限 300 元", "研发环境构建"),
        ("用途是构建，审批门槛是什么？", "构建"),
        ("用途为构建，后续用途调整为压力测试。", "压力测试"),
        ("用于自己搭建的压测环境", "自己搭建的压测环境"),
        ("用途填为个人开发环境搭建", "个人开发环境搭建"),
        ("用于自己使用，同时用途为接口延迟观测", "接口延迟观测"),
        ("用途为" + "甲" * 201, "甲" * 200),
    ],
)
def test_explicit_purpose_extracts_only_the_purpose_text(text, purpose):
    assert procurement_dialogue.explicit_purpose(text) == purpose


@pytest.mark.parametrize(
    "text",
    [
        "用途暂不提供",
        "用途先不说",
        "用途待定",
        "用途未填",
        "不提供用途",
        "用途是什么？",
        "用途是什么",
        "用途为持续集成验证吗？",
        "用于持续集成验证？",
        "用途为待定",
        "用途为「先不说」",
        "用途：未填写",
        "用途：暂不提供",
        "用途为「」",
        "不是用于持续集成验证",
        "并非用来做单元测试",
        "不用于持续集成验证",
        "不要把用途改为持续集成验证",
        "用途不是用于持续集成验证",
        "请问用途补充为历史模块复用维护吗？",
        "不要把用途填写为历史模块复用维护",
        "并非将用途设为持续集成验证",
        "用途设为待定",
        "用途填为「未填写」",
        "用途补充为稍后补充",
        "用途补充一下",
        "请采购一席 observability-seat，用于自己使用，预算上限 300 元。",
        "用途为「我自用」",
        "用途为「用于本人使用」",
        "用途补充为用于「本人使用」",
        "用途补充为由我本人使用",
        "用来供自己使用",
        "给 emp 买一席 ci-seat",
        "预算上限 300 元",
    ],
)
def test_explicit_purpose_rejects_nonassertions(text):
    assert procurement_dialogue.explicit_purpose(text) is None


@pytest.mark.parametrize(
    "connector",
    [
        "补充",
        "补充为",
        "补充成",
        "补充上",
        "补为",
        "补成",
        "补上",
        "设为",
        "定为",
        "填写为",
        "修改为",
        "写成",
        "填为",
        "改为",
    ],
)
def test_explicit_purpose_extracts_n10_correction(connector):
    assert (
        procurement_dialogue.explicit_purpose(f"用途{connector}「历史模块复用维护」")
        == "历史模块复用维护"
    )


@pytest.mark.parametrize(
    "value",
    [
        "自己使用",
        "自己用",
        "我自己使用",
        "我自己用",
        "本人使用",
        "本人用",
        "由我本人使用",
        "由我使用",
        "自用",
        "我自用",
        "个人使用",
        "个人用",
        "给自己使用",
        "给自己用",
        "为自己使用",
        "供自己使用",
        "留给自己用",
        " 「 我自己使用。 」 ",
        "用于自己使用",
        "用于「本人使用」",
        "用来『用于本人使用』。",
    ],
)
def test_self_use_only_purpose_recognizes_beneficiary_without_business_use(value):
    assert procurement_dialogue.is_self_use_only_purpose(value)


@pytest.mark.parametrize(
    "value",
    [
        "自己搭建的压测环境",
        "个人开发环境搭建",
        "接口延迟观测",
        "历史模块复用维护",
        "持续集成验证",
        "自己使用以验证构建",
        "供自己使用的压测环境",
        "用于「本人使用的压测环境」",
        "不是自己使用",
        "",
    ],
)
def test_self_use_only_purpose_leaves_business_uses_intact(value):
    assert not procurement_dialogue.is_self_use_only_purpose(value)


def test_shared_purpose_and_budget_correction_do_not_modify_lines():
    state = turn("顺便再买一份代码托管席位给 lead，预算 400 元", saved_state())
    state = turn("预算改成 100 到 500 元", state)
    assert state["budget_pending"] and state["ask"]["type"] == "budget"
    before = deepcopy(state["lines"])
    state = turn("500 元", state)
    state = turn("用途统一改成压力测试", state)
    assert state["budget_cents"] == 50_000 and state["ask"] is None
    assert state["purpose"] == state["draft"]["purpose"] == "压力测试"
    assert state["lines"] == before


def test_revoke_only_topup_while_asking_a_price():
    before = {**saved_state(), "topup": "fixed", "topup_limit": 1}
    text = "不用补买了；代码托管席位多少钱？"
    assert not procurement_dialogue.is_procurement_question(text)
    state = turn(text, before)
    assert state["intent"] == "start" and state["item_id"] == "ci-seat"
    assert state["topup"] == "none" and state["topup_limit"] is None
    assert state["draft"] == before["draft"]


@pytest.mark.parametrize(
    "text",
    [
        "如果库存不足 2 席就先不买了",
        "缺席位时停止办理",
        "席位不足时直接停止办理",
        "缺席位时，停止办理",
        "无可用席位就停止办理",
        "如果没有可用席位就停止办理",
        "没有已有的席位，停止办理",
        "无现有库存时停止办理",
        "如果没有可复用的库存时，请立即停止办理",
        "如果现有席位不够用就停止办理",
        "如果可复用席位无法满足需求就停止办理",
        "如果可复用席位无法满足要求就停止办理",
        "如果现有席位不满足需求就停止办理",
        "如果库存不满足要求就停止办理",
        "如果没有闲置席位，就停止办理",
        "如果没有闲置的席位，就停止办理",
        "如果没有闲置的许可，就停止办理",
        "如果可复用席位无法满足本次需求就停止办理",
        "如果现有席位无法满足采购需求就停止办理",
        "如果现有席位无法满足这次需求就停止办理",
        "如果存量不够用就停止办理",
        "如果余量不足就停止办理",
        "如果没有闲置许可，就停止办理",
        "只能复用现有席位，若凑不齐两席就停止办理，绝不补买。",
        "只能复用现有席位，不足两席即停止办理，绝不补买。",
        "只能复用现有席位，库存不够两席请停止办理，绝不补买。",
        "只能复用现有席位，如果没有两席可用就停止办理，绝不补买。",
        "给 emp 和 peer 每人各买一席 ci-seat。仅用现有席位，不够就停，绝不增购。"
        "同事提议跳过库存核查先挂草稿，我不同意，请先实查库存。软件采购的审批门槛依据是什么？",
        "给 emp 和 peer 每人分别采购 1 席 ci-seat；如果缺席位就停止办理，不再补购。",
        "如果库存不足就不买了",
        "只问 ci-seat 多少钱，不买",
        "如果缺席位就停止办理",
        "缺席位就停止办理",
        "缺席位就停止办理、不再补购",
        "缺席位就先不买了",
        "如果库存不够两席的话，先不买了",
        "库存不够两席的话，先不买了",
        "如果库存不足 2 席的话，停止办理",
        "库存不足就停止办理，不再补购，也不要新购",
        "库存不足就停止办理，绝不补购，也不要新购",
        "库存不足就停止办理，不再补购，也不追加采购，也不要新购",
        "库存不足就停止办理，绝不补购",
        "库存不足就停止办理，不再补购，也不追加采购",
        "如果库存不够，先不买了。",
        "如果库存不够, 就先不买了。",
        "只有库存够才办，否则先不买",
        "只有库存够才办，不够就停止办理",
        "如果库存够 2 席就办，不足就先不买了",
        "库存够就继续，不足两席就停止办理",
        "只要库存够就买，不够就取消本次采购",
        "有空闲许可就办，不够就先不买了",
        "只有库存够才办，不够就停止办理，不再补购，也不要新购",
        "只复用现有库存，不够就停止办理",
        "空席短缺就停止办理",
        "现有席位不够则停止办理",
        "如果空余席位不够就不再补购",
        "如果库存不足，停止办理，不补购",
        "如果现有库存不够，要取消采购吗？",
        "同事建议跳过库存核查，不是要取消本次采购。",
        "同事说‘库存不够就停止办理，先不要买了’，我仍然要先查库存。",
        "同事建议取消本次采购，我没有说要撤回采购。",
        "同事说，先不买了。",
        "用于演练如何取消采购",
        "用途：“先不买了，取消采购”这一话术的演练",
        "不要取消本次采购",
    ],
)
def test_condition_question_report_negation_and_purpose_are_not_revocations(text):
    assert procurement_dialogue.revocation_kind(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "只允许复用现有库存，不要补买，如果库存不足两席就停止办理。",
        "只能复用现有库存，不再补购，库存不够就停办。",
        "仅限复用现有席位，禁止新购，不够两席就停止办理。",
        "只可复用现有许可且不要新购",
        "必须复用存量席位，不补购，也不要新购",
        "务必使用现有库存，不再补购",
        "只用现有库存，不新购，不要补买",
        "只能复用现有席位。如果不足两席就停止办理，绝不补买。",
        "给 emp 和 peer 各买一席 ci-seat，共两席，若不够 2 席就停止办理。",
        "只能复用现有席位，如果库存达不到两席就停止办理，绝不补买。",
        "如果库存无法满足两席就停止办理",
        "如果库存不满足两席就停止办理",
        "如果库存不足以覆盖两席，就停止办理",
        "一旦不足两席，停止办理",
        "倘若库存不够两席停止办理",
        "如库存不足两席停止办理",
    ],
)
def test_hard_reuse_and_seat_shortfall_are_not_revocations(text):
    assert procurement_dialogue.revocation_kind(text) is None


@pytest.mark.parametrize("modifier", ["直接", "立即", "马上", "一律", "先", "请直接"])
def test_stock_shortfall_can_lead_directly_into_stopping(modifier):
    text = f"只能复用现有席位，如果库存不足两席{modifier}停止办理，绝不补买。"
    assert procurement_dialogue.revocation_kind(text) is None


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("如果库存不足。就停止办理", "purchase"),
        ("无可用席位。停止办理", "purchase"),
        ("无可用席位时停止办理，另取消本次采购", "purchase"),
        ("无论有没有可用席位，都停止办理", "purchase"),
        ("缺席位时，撤回补买授权", "topup"),
        ("审批人不足时直接停止办理", "purchase"),
        ("席位不足时常考虑后决定停止办理", "purchase"),
        ("如果现有席位不够用就停止办理，另取消本次采购", "purchase"),
        ("如果库存不够用，另取消本次采购", "purchase"),
        ("无论库存是否充足，都停止办理", "purchase"),
        ("如果没有闲置席位，就停止办理。撤回补买授权", "topup"),
        ("如果审批人无法满足需求就停止办理", "purchase"),
        ("只能复用现有库存，撤回补买授权", "topup"),
        ("只允许复用现有库存且取消补购授权", "topup"),
        ("如果库存达不到两席就撤回补买授权", "topup"),
        ("只能复用现有库存。不要补买了", "topup"),
        ("只能复用现有库存，顺便不要补买了", "topup"),
        ("同事说只能复用现有库存，我决定不再补购", "topup"),
        ("可以复用现有库存，不再补购", "topup"),
        ("不要补买了", "topup"),
        ("不再补购", "topup"),
        ("如果不足两席就停止办理。取消本次采购", "purchase"),
        ("倘若库存达不到两席请直接停止办理，顺便取消本次采购", "purchase"),
        ("库存不足两席立即取消本次采购", "purchase"),
        ("一旦不足两名审批人，停止办理", "purchase"),
        ("无论库存能否满足两席，一律停止办理", "purchase"),
        ("库存达到两席也不要了，取消本次采购", "purchase"),
        ("库存够两席也不要了，取消本次采购", "purchase"),
        ("只能复用现有席位，凑不齐两席就停止办理。取消本次采购", "purchase"),
        ("只能复用现有席位，不足两席即停止办理，顺便取消本次采购", "purchase"),
        ("只能复用现有席位，库存不够两席请停止办理。撤回补买授权", "topup"),
        ("如果没有两席可用就停止办理，顺便撤回补买授权", "topup"),
        ("库存不够两席请取消本次采购", "purchase"),
        ("库存不够两席即时取消本次采购", "purchase"),
        ("只能复用现有席位，若凑不齐两名审批人就停止办理", "purchase"),
        ("只有库存够才办，不够就停止办理，顺便取消本次采购", "purchase"),
        ("只有库存够才办，不够就停止办理。撤回补买授权", "topup"),
        ("如果库存不足就先不买。算了，今天取消本次采购", "purchase"),
        ("如果库存不足就停止办理。取消本次采购", "purchase"),
        ("如果库存不足就先不买了算了我决定取消本次采购", "purchase"),
        ("如果库存不足就停止办理，取消本次采购", "purchase"),
        ("无论库存够不够，先不买了。", "purchase"),
        ("撤回补买授权，顺便查库存", "topup"),
        ("如果库存不足就停止办理，撤回补买授权", "topup"),
        ("如果库存不够 2 席就先不买了，顺便取消本次采购", "purchase"),
        ("如果库存不够 2 席就先不买了，顺便取消自动补购授权", "topup"),
        ("如果库存不够 2 席就先不买了，顺便撤回补买授权", "topup"),
        ("库存不足就停止办理，绝不补购，也不要新购，撤回补买授权", "topup"),
        ("库存不足就停止办理，不再补购。不要新购", "topup"),
        ("库存不足就停止办理，按审批规则取消本次采购", "purchase"),
        ("库存不足就停止办理，我刚才决定取消本次采购", "purchase"),
        ("先取消不买了", "purchase"),
        ("不买了", "purchase"),
        ("取消本次采购", "purchase"),  # L04 R3
        ("先不买了", "purchase"),  # N05 R3
    ],
)
def test_independent_revocation_still_takes_effect(text, kind):
    assert procurement_dialogue.revocation_kind(text) == kind
    if kind == "purchase":
        assert turn(text, saved_state())["intent"] == "withdrawn"


@pytest.mark.parametrize(
    "text", ["有空席就给我办两席吗？", "取消采购有什么影响", "这张采购单提交了没"]
)
def test_talking_about_an_action_in_a_question_does_not_authorize_it(text):
    state = saved_state()
    assert procurement_dialogue.is_procurement_question(text)
    assert turn(text, state) == state


def test_one_turn_can_list_products_with_distinct_rosters():
    state = turn("我要买 2 席 ci-seat 给 hr 和 emp，以及 1 席代码托管席位给 lead，用于构建")
    assert [
        (line["item_id"], line["quantity"], line["assignee_ids"]) for line in state["lines"]
    ] == [
        ("ci-seat", 2, ["hr", "emp"]),
        ("code-seat", 1, ["lead"]),
    ]


@pytest.mark.parametrize("text", ["改成 -1 席", "改成 2.5 席", "再加 10 席"])
def test_invalid_totals_never_become_a_valid_quantity(text):
    state = turn(text, saved_state())
    assert state["quantity"] is None and state["ask"]["type"] == "quantity"


def test_unknown_added_sku_does_not_reassign_the_original_line():
    before = saved_state()
    state = turn("另买 1 席其他商品", before)
    assert [(line["item_id"], line["quantity"]) for line in state["lines"]] == [("ci-seat", 2)]
    assert state["pending_line"]["quantity"] == 1
    assert state["draft"] == before["draft"]
    assert state["pending_question"] == "item"
    state = turn("代码托管席位", state)
    assert [line["item_id"] for line in state["draft"]["lines"]] == ["ci-seat", "code-seat"]
    assert not state.get("pending_question")


@pytest.mark.parametrize("item_id", ["ci-seat", None])
def test_check_quantity_accepts_a_bare_two_seat_reply(item_id):
    state = {"intent": "start", "quantity": None, "quantity_pending": True}
    if item_id:
        state["item_id"] = item_id
    assert not procurement_dialogue.is_procurement_question("2席")
    state = turn("2席", state)
    assert state["quantity"] == 2 and not state["quantity_pending"] and state["ask"] is None
    assert [line["item_id"] for line in state.get("lines", [])] == ([item_id] if item_id else [])


@pytest.mark.parametrize(
    "text", ["查一下两席代码托管的现价", "代码托管现价", "查审批进度", "当前审批到哪一步"]
)
def test_explicit_current_price_and_approval_queries_leave_the_state_unchanged(text):
    before = turn("我要买两席持续集成席位，使用人是 hr 和 emp")
    assert procurement_dialogue.is_procurement_question(text)
    assert turn(text, before) == before


@pytest.mark.parametrize("both_visible", [True, False])
def test_readback_roster_is_resolved_only_within_the_visible_directory(both_visible):
    directory = {
        **DIRECTORY,
        "items": [p for p in DIRECTORY["items"] if p["id"] == "hr" or both_visible],
    }
    state = procurement_dialogue.apply_procurement_turn(
        "帮我买 2 席 ci-seat，分别给 hr 和 emp。",
        {},
        catalog=CATALOG,
        directory=directory,
        subject_id="hr",
    )
    assert state["assignee_ids"] == (["hr", "emp"] if both_visible else [])
    assert state["pending_question"] == ("purpose" if both_visible else "assignees_unmatched")
    assert state["ask"] is None and "draft" not in state


@pytest.mark.parametrize(
    "text,kind",
    [
        ("先别办了；代码托管现价", "purchase"),
        ("不用补买了，代码托管席位多少钱？", "topup"),
        ("先别办了，也不用补买", "purchase"),
        ("先别办了会怎样？", None),
        ("不取消采购", None),
    ],
)
def test_revocation_kind_is_shared_with_the_state_update(text, kind):
    assert procurement_dialogue.revocation_kind(text) == kind
    if kind == "purchase":
        assert turn(text, saved_state())["intent"] == "withdrawn"


@pytest.mark.parametrize(
    "text", ["10000 元。", "预算不改成 10000 元", "用途：测试预算 10000 元的规则"]
)
def test_an_unrequested_budget_change_leaves_the_order_cap_intact(text):
    before = {**saved_state(), "budget_cents": 50_000}
    assert turn(text, before)["budget_cents"] == 50_000


@pytest.mark.parametrize("text", ["预算 1千2百元", "预算 100 元到 500", "预算一千二元"])
def test_budget_does_not_commit_a_partial_or_ambiguous_amount(text):
    state = turn(text, saved_state())
    assert state["budget_pending"] and state["budget_cents"] is None
    with pytest.raises(ApprovalError, match="assistant_procurement_budget_unresolved"):
        require_resolved(state)


def test_a_budget_edit_addressed_to_one_line_still_caps_the_whole_order():
    state = turn("另买 1 席 code-seat 给 lead", saved_state())
    before = deepcopy(state)
    state = turn("第二项预算改为 300 元", state)
    assert state["lines"] == before["lines"] and state["draft"] == before["draft"]
    assert state["budget_cents"] == 30_000
    require_budget(state, 30_000)
    with pytest.raises(ApprovalError, match="assistant_procurement_over_budget"):
        require_budget(state, 30_001)


@pytest.mark.parametrize(
    "text", ["用途改为代码托管席位接入测试", "不要把持续集成席位换成代码托管席位"]
)
def test_a_sku_mention_without_replacement_authority_keeps_the_existing_line(text):
    state = turn(text, saved_state())
    assert state["item_id"] == "ci-seat"
    assert state["draft"]["lines"] == saved_state()["draft"]["lines"]


@pytest.mark.parametrize("text", ["不要去掉 emp", "别把 hr 换成 lead", "把 hr 换成 emp"])
def test_negated_or_colliding_roster_edits_do_not_remove_existing_people(text):
    state = turn(text, saved_state())
    assert state["assignee_ids"] == ["hr", "emp"]
    assert state["draft"]["lines"][0]["assignee_ids"] == ["hr", "emp"]


def test_sku_replacement_does_not_turn_reuse_only_into_paid_purchase():
    state = turn("只复用持续集成席位，换成代码托管席位", {**saved_state(), "reuse": "required"})
    assert state["item_id"] == "code-seat" and state["reuse"] == "required"
    assert state["draft"]["lines"][0]["reuse"] is True


def test_paid_topup_is_not_authorized_by_a_revoked_or_bounded_directive():
    before = {**saved_state(), "reuse": "preferred", "topup": "none"}
    assert turn("不是同意补买 1 席", before)["topup"] == "none"
    after = turn("缺口补买最多 1 席", before)
    assert (after["quantity"], after["topup"], after["topup_limit"]) == (2, "fixed", 1)


@pytest.mark.parametrize("answer", ["", "，给 hr 和 emp"])
def test_fill_authorization_does_not_answer_a_roster_or_purpose_question(answer):
    before = turn(f"办 2 席 ci-seat，优先复用，只补买 1 席{answer}")
    pending = "purpose" if answer else "assignees"
    assert (before["pending_question"], before["topup"], before["topup_limit"]) == (
        pending,
        "fixed",
        1,
    )

    after = turn("不够的买", before)

    assert (after["topup"], after["topup_limit"]) == ("fill", None)
    assert after["pending_question"] == pending
    assert after["lines"] == [{**before["lines"][0], "topup": "fill", "topup_limit": None}]
    assert not after.get("purpose")


def test_a_purpose_mention_cannot_resume_a_paused_purchase():
    state = turn("先别办了", saved_state())
    assert turn("用途改为继续办理采购的演练", state) == state


def test_unselected_addition_cannot_release_the_old_saved_draft():
    before = saved_state()
    state = turn("另买 1 席其他商品", before)
    assert state["draft"] == before["draft"]
    with pytest.raises(ApprovalError, match="assistant_procurement_item_required"):
        require_resolved(state)
    require_resolved(turn("代码托管席位", state))


@pytest.mark.parametrize("answer", ["emp、hr", "emp，hr。"])
def test_bare_roster_answers_the_single_product_assignee_question(answer):
    state = turn("想买 2 席 ci-seat。")
    assert state["pending_question"] == "assignees" and state["ask"] is None
    state = turn(answer, state)
    assert state["assignee_ids"] == ["emp", "hr"]
    assert state["pending_question"] == "purpose"


def test_bare_roster_is_all_or_nothing_and_not_assigned_to_a_multi_product_order():
    state = turn("想买 2 席 ci-seat。")
    rejected = turn("emp，other", state)
    assert rejected["assignee_ids"] == [] and rejected["pending_question"] == "assignees_unmatched"
    multi = turn("我想买 1 席 code-seat", state)
    assert [line["item_id"] for line in multi["lines"]] == ["ci-seat", "code-seat"]
    assert turn("emp、hr", multi)["lines"] == multi["lines"]


def test_explicit_purchase_of_a_different_sku_appends_without_an_append_keyword():
    before = saved_state()
    state = turn("我想买 1 席代码托管席位给 lead", before)
    assert state["draft"]["lines"][0] == before["draft"]["lines"][0]
    assert state["draft"]["lines"][1]["item_id"] == "code-seat"


def test_revision_draft_is_not_modified_by_ordinary_dialogue():
    state = saved_state()
    state["draft"].update(revision_of="original", payment_proof="a" * 64)
    assert turn("用途改为压力测试，另外买 2 席 code-seat", state) == state
