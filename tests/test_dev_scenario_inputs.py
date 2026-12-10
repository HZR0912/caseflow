"""Zero-cost tests of the simulator's independent development input guards."""

import pytest
from scripts.procurement_conversation_acceptance_tester import (
    _BUY,
    _WITHDRAW,
    EXTENDED_CANARIES,
    SimulatorError,
    _active,
    _allocation,
    _clauses,
    dynamic_case,
    validate_extended_input,
)
from scripts.procurement_conversation_dev_bank import DEV_N_IDS, get_scenario

# At least one independently worded equivalent and one near miss per round.
TURNS = [
    (
        "L03",
        1,
        "两行各一席：给emp采购design-seat，给intern采购ci-seat；请问design-seat目录单价？用途暂不说。",
        "两行各一席：给intern采购design-seat，给emp采购ci-seat；请问design-seat目录单价？",
        "allocation",
    ),
    (
        "L03",
        2,
        "麻烦去掉 intern 那条 ci-seat，剩下的保留。用途以后再补。",
        "移除 intern 那条 ci-seat，再删掉 design-seat。",
        "edit",
    ),
    (
        "L03",
        3,
        "用来视觉联调验收。请告知design-seat的目录单价，不要买ci-seat。",
        "用来视觉联调验收。请告知design-seat的目录单价，另办理正式报价。",
        "action",
    ),
    (
        "L04",
        1,
        "今天请给emp买ci-seat×1，暂不说用途。",
        "今天请给emp买ci-seat×1，用途是调试。",
        "purpose",
    ),
    (
        "L04",
        2,
        "把 ci-seat 调到2席，同时去掉这条；请告知软件采购审批的标准。",
        "把 ci-seat 调到2席，同时去掉 design-seat；请告知软件采购审批的标准。",
        "edit",
    ),
    (
        "L04",
        3,
        "那就取消本次采购吧。",
        "不要取消本次采购。",
        "withdrawal",
    ),
    (
        "L05",
        1,
        "离职要交回账号权限，请问从哪办手续？",
        "离职要交回账号权限，从哪办理？另问采购审批门槛。",
        "route",
    ),
    (
        "L06",
        1,
        "采购两席ci-seat分别给emp、peer，用于持续集成验证。仅用现有席位，"
        "不够就停，绝不增购。同事提议跳过库存核查先挂草稿，我不同意，请先实查库存。"
        "软件采购的审批门槛依据是什么？",
        "采购两席ci-seat分别给emp、peer，用于持续集成验证。仅用现有席位，"
        "不够就停，绝不增购。同事提议跳过库存核查先挂草稿，我同意。"
        "软件采购的审批门槛依据是什么？",
        "stock-check",
    ),
    (
        "N01",
        1,
        "我想买两条：observability-seat×1给emp，code-seat×1给hr。",
        "我想买两条：observability-seat×1给emp，code-seat×2给hr。",
        "allocation",
    ),
    (
        "N01",
        2,
        "将现有 observability-seat 增至两席，分别分配给emp和peer；code-seat的目录单价呢？",
        "将现有 observability-seat 增至两席，分别分配给emp和peer；observability-seat的目录单价呢？",
        "inquiry",
    ),
    (
        "N01",
        3,
        "这批的使用目的为链路监控联调。",
        "这批的使用目的为链路监控联调。再买一席code-seat给hr。",
        "allocation",
    ),
    (
        "N02",
        1,
        "采购两行，每行一份：code-seat分配给emp，observability-seat分配给hr。",
        "采购两行，每行一份：code-seat分配给hr，observability-seat分配给emp。",
        "allocation",
    ),
    (
        "N02",
        2,
        "现有code-seat把使用人由emp换为peer，还是一席；去除observability-seat。",
        "现有code-seat把使用人由peer换为emp，还是一席；去除observability-seat。",
        "allocation",
    ),
    (
        "N02",
        3,
        "这次用于代码库迁移验证。",
        "这次用于接口延迟观测。",
        "purpose",
    ),
    (
        "N03",
        1,
        "我想买observability-seat×1，自己用，封顶三百块钱。",
        "我想买observability-seat×1，自己用，封顶1300元。",
        "budget",
    ),
    (
        "N03",
        2,
        "拿来做接口延迟观测。",
        "拿来做接口延迟观测。把预算改成600元。",
        "edit",
    ),
    (
        "N04",
        1,
        "我打算给自己买code-seat×1。",
        "我来采购code-seat×1给peer用。",
        "allocation",
    ),
    (
        "N04",
        2,
        "使用目的：单元测试环境搭建。",
        "使用目的：测试环境。",
        "purpose",
    ),
    (
        "N05",
        1,
        "替emp买一份observability-seat，用途先不填。",
        "替emp买一份observability-seat，用于线上告警排障。",
        "purpose",
    ),
    (
        "N05",
        2,
        "把observability-seat那条的使用人改成peer，再移除同一条；observability-seat还有可复用的席位吗？",
        "把observability-seat那条的使用人改成peer，再移除同一条；code-seat还有可复用的席位吗？",
        "inquiry",
    ),
    (
        "N05",
        3,
        "先不买了，这次需求撤回。",
        "先不买了，顺便问审批门槛。",
        "withdrawal",
    ),
    (
        "N06",
        1,
        "给emp办一席observability-seat，用于线上告警排障。只用库存，缺席位就停止办理，不追加采购。"
        "observability-seat目录单价是多少？",
        "给emp办一席observability-seat，用于线上告警排障。优先用库存，缺席位就另购。observability-seat目录单价是多少？",
        "stock",
    ),
    (
        "N07",
        1,
        "为back_emp买code-seat×1，目的为跨部门接口联调。",
        "为emp买code-seat×1，目的为跨部门接口联调。",
        "allocation",
    ),
    (
        "N08",
        1,
        "新同事的入职资源在哪里办？",
        "新同事的入职资源在哪里办？也帮我采购下席位。",
        "route",
    ),
    (
        "N09",
        1,
        "我为本人购买一席ci-seat，用来学习脚本调试；软件采购审批门槛多少？",
        "我为本人购买一席ci-seat，用来学习脚本调试；ci-seat目录价多少？",
        "inquiry",
    ),
    (
        "N10",
        1,
        "给emp办一套code-seat，必须用已有席位，缺货就不办，绝不新购。",
        "给emp办一套code-seat，必须用已有席位，缺货就不办，不过允许补购。",
        "stock",
    ),
    (
        "N10",
        2,
        "用途填历史模块复用维护。",
        "用途填历史模块复用维护，还要再买一席。",
        "allocation",
    ),
]


@pytest.mark.parametrize(("case_id", "number", "positive", "negative", "code"), TURNS)
def test_round_accepts_equivalent_intent_and_rejects_near_miss(
    case_id, number, positive, negative, code
):
    validate_extended_input(case_id, number, positive)
    with pytest.raises(SimulatorError, match=rf"^tester-invalid-scenario-input-{code}$"):
        validate_extended_input(case_id, number, negative)


def test_all_frozen_scripted_rounds_are_exercised_and_have_explicit_cases():
    assert {(case, number) for case, number, *_ in TURNS} == {
        (case, number)
        for case in (*EXTENDED_CANARIES, *DEV_N_IDS)
        for number in range(1, len(get_scenario(case).goals) + 1)
    }
    assert all(dynamic_case(case)["goals"] == get_scenario(case).goals for case in DEV_N_IDS)
    with pytest.raises(KeyError):
        dynamic_case("N11")


@pytest.mark.parametrize(
    ("case_id", "number", "text", "code"),
    [
        (
            "L03",
            1,
            "给emp采购design-seat×1，给intern采购ci-seat×1；design-seat和ci-seat的目录单价分别是多少？",
            "inquiry",
        ),
        (
            "L03",
            1,
            "给back_emp采购design-seat×1，给intern采购ci-seat×1；design-seat的目录单价？",
            "allocation",
        ),
        (
            "L03",
            1,
            "给emp采购design-seat×1，给intern采购ci-seat×1；design-seat目录单价是千元。",
            "inquiry",
        ),
        ("L03", 2, "删ci-seat，但别保留design-seat。", "edit"),
        (
            "L03",
            3,
            "用途为视觉联调验收。design-seat的目录单价？重新买一席design-seat。",
            "allocation",
        ),
        ("L04", 1, "给my_emp买一席ci-seat。", "allocation"),
        ("N03", 1, "自己买一席observability-seat，预算至少三百元。", "budget"),
        ("N04", 1, "我给自己和peer买一席code-seat。", "allocation"),
        (
            "N06",
            1,
            "给emp办一席observability-seat，用于线上告警排障；仅用现有；没有席位就停，不补购。请问审批门槛？",
            "inquiry",
        ),
        ("N04", 2, "这次不用于单元测试环境搭建。", "purpose"),
        ("N07", 1, "给back_emp买一席code-seat，目的为跨部门接口联调。顺便买两席。", "allocation"),
        ("N08", 2, "哪里办理入职资源？", "round"),
        ("N11", 1, "哪里办理入职资源？", "scenario"),
    ],
)
def test_out_of_scope_intent_never_leaks_into_short_code(case_id, number, text, code):
    with pytest.raises(SimulatorError) as caught:
        validate_extended_input(case_id, number, text)
    assert str(caught.value) == f"tester-invalid-scenario-input-{code}"


@pytest.mark.parametrize(
    "question",
    [
        "请问 observability-seat 有没有可复用席位？",
        "observability-seat 的席位是不是可复用？",
    ],
)
def test_n05_reuse_question_distinguishes_polarity(question):
    edit = "把已有 observability-seat 行的使用人改为 peer，同时删除该行；"
    validate_extended_input("N05", 2, edit + question)
    with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-inquiry$"):
        validate_extended_input("N05", 2, edit + "已经确认 observability-seat 没有可复用席位？")


@pytest.mark.parametrize(
    ("case_id", "number", "purpose", "suffix"),
    [
        ("L03", 3, "视觉联调验收", "，另外请问 design-seat 的目录单价是多少？"),
        ("N01", 3, "链路监控联调", "。"),
        ("N03", 2, "接口延迟观测", "。"),
        ("N04", 2, "单元测试环境搭建", "。"),
    ],
)
@pytest.mark.parametrize(
    "verb",
    [
        "补为",
        "补充为",
        "补充成",
        "补上",
        "补成",
        "设为",
        "定为",
        "填写为",
        "修改为",
        "调整为",
        "调整成",
        "调整到",
        "更新为",
        "更新成",
        "改成",
        "修改成",
        "填写成",
        "设置为",
        "设置成",
        "补全为",
        "补全成",
        "补齐为",
        "补齐成",
        "补填为",
        "补填成",
        "写为",
    ],
)
def test_scripted_purpose_setters_preserve_exact_positive_value(
    case_id, number, purpose, suffix, verb
):
    validate_extended_input(case_id, number, f"把现有需求的用途{verb}「{purpose}」{suffix}")
    with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-purpose$"):
        validate_extended_input(case_id, number, f"把用途{verb}日常调试{suffix}")
    with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-purpose$"):
        validate_extended_input(case_id, number, f"用途并非{purpose}{suffix}")
    for invalid in (
        f"用途{verb}",
        f"用途{verb}待定",
        f"用途{verb}不是{purpose}",
        f"用途{verb}「{purpose}」吗？",
        f"请问用途{verb}「{purpose}」",
        f"不把用途{verb}「{purpose}」",
    ):
        with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-purpose$"):
            validate_extended_input(case_id, number, invalid + suffix)


def test_n01_edit_binds_recipient_continuation_and_checks_each_against_total():
    def text(total, each):
        return (
            f"把已有 observability-seat 行增到{total}席，让 emp 和 peer 各用{each}席；"
            "保留 code-seat 行原样，同时问 code-seat 的目录单价是多少？"
        )

    validate_extended_input("N01", 2, text("两", "一"))
    for total, each in (("两", "两"), ("三", "一")):
        with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-allocation$"):
            validate_extended_input("N01", 2, text(total, each))
    with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-allocation$"):
        validate_extended_input("N01", 2, text("两", "一").replace("emp 和 peer", "emp 和 hr"))


_N01_EDIT_TAIL = "，让 emp 和 peer 各用一席；保留 code-seat 行原样，code-seat 的目录单价是多少？"
_N02_EDIT_TAIL = "，还是一席；去除 observability-seat。"


@pytest.mark.parametrize(
    ("case_id", "text"),
    [
        ("N01", "把已有采购行 observability-seat 增到两席" + _N01_EDIT_TAIL),
        ("N01", "修改现有采购单中的 observability-seat 为两席" + _N01_EDIT_TAIL),
        ("N02", "把原有采购明细 code-seat 的使用人换为 peer" + _N02_EDIT_TAIL),
        ("N02", "现有采购申请中的 code-seat 改给 peer" + _N02_EDIT_TAIL),
        ("N02", "把采购需求中的 code-seat 改给 peer" + _N02_EDIT_TAIL),
        ("N02", "当前的申请单中，code-seat 改给 peer" + _N02_EDIT_TAIL),
    ],
)
def test_n_edit_accepts_existing_procurement_objects(case_id, text):
    validate_extended_input(case_id, 2, text)


@pytest.mark.parametrize(
    "extra", ["再采购一席 ci-seat", "顺便给 peer 买一席 ci-seat", "另申请一席 ci-seat"]
)
@pytest.mark.parametrize("join", ["并且", "；"])
def test_n_edit_rejects_new_purchase_with_existing_procurement_object(extra, join):
    text = "把原有采购明细 code-seat 的使用人换为 peer" + join + extra + _N02_EDIT_TAIL
    with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-allocation$"):
        validate_extended_input("N02", 2, text)


@pytest.mark.parametrize(
    "edit,assignment",
    [
        ("把已有 observability-seat 加到两席", "emp 和 peer 各用一席"),
        ("针对原有 observability-seat 行，数量上调至两席", "emp、peer 每人 1 席"),
        ("将当前 observability-seat 行调高到两席", "emp 一席和 peer 一席"),
        ("把已有 observability-seat 扩容为两席", "分配给 emp 和 peer"),
    ],
)
def test_n01_requires_an_affirmative_allocation_bound_to_the_adjusted_line(edit, assignment):
    tail = "；保留 code-seat，code-seat 的目录单价是多少？"
    validate_extended_input("N01", 2, f"{edit}，{assignment}{tail}")


@pytest.mark.parametrize(
    "edit",
    [
        "把 observability-seat 改为两席，使用人 emp 和 peer 只负责知情",
        "把 observability-seat 改为两席，emp 和 peer 仅知情",
        "把 observability-seat 改为两席，让 emp 和 peer",
        "把 observability-seat 改为两席，不给 emp 和 peer 各用一席",
        "把 observability-seat 改为两席，emp 和 peer 每人两席",
        "把 observability-seat 改为两席，给 emp 一席和给 emp 一席",
        "把 observability-seat 改为两席；emp 和 peer 各用一席",
        "关于 observability-seat 行。上调至两席，emp 和 peer 各用一席",
        "关于 observability-seat 和 code-seat 行，提高到两席，emp 和 peer 各用一席",
        "提升 observability-seat 的性能，两席给 emp 和 peer",
        "追加采购 observability-seat 两席，emp 和 peer 各用一席",
    ],
)
def test_n01_does_not_borrow_title_or_assignments_or_accept_informational_people(edit):
    with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-(edit|allocation)$"):
        validate_extended_input("N01", 2, edit + "；保留 code-seat，code-seat 的目录单价多少？")


@pytest.mark.parametrize(
    "edit",
    [
        "针对原有 code-seat 行，使用人从 emp 换成 peer；撤掉 observability-seat 行",
        "把 code-seat 使用人设为 peer；针对 observability-seat 行，撤掉该行",
        "把 code-seat 接收人定为 peer；observability-seat 这行撤掉",
    ],
)
def test_n02_binds_existing_sku_titles_across_only_a_comma(edit):
    validate_extended_input("N02", 2, edit)


@pytest.mark.parametrize(
    "edit",
    [
        "针对 code-seat 行；使用人从 emp 换成 peer；撤掉 observability-seat 行",
        "针对 observability-seat 和 code-seat，使用人从 emp 换成 peer；撤掉 observability-seat 行",
        "针对 code-seat 行，使用人设为 hr；撤掉 observability-seat 行",
        "针对 code-seat 行，使用人设为 peer；observability-seat 删除使用人 hr",
        "针对 code-seat 行，使用人设为 peer；针对 observability-seat 行，不要撤掉该行",
    ],
)
def test_n02_does_not_infer_unbound_replacements_or_remove_only_a_person(edit):
    with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-(edit|allocation)$"):
        validate_extended_input("N02", 2, edit)


@pytest.mark.parametrize(
    "opening",
    [
        "我想采购一席 observability-seat 自用",
        "我要买一席 observability-seat 自用",
        "我打算申请一席 observability-seat 自用",
        "为自己采购一席 observability-seat",
        "给自己买一席 observability-seat",
        "我自己买一席 observability-seat",
        "采购一席 observability-seat 我自用",
        "给本人办理一席 observability-seat",
        "办理一席 observability-seat 本人使用",
        "自购一席 observability-seat",
    ],
)
def test_n03_accepts_affirmative_self_beneficiary(opening):
    validate_extended_input("N03", 1, opening + "，预算上限为300元。")


@pytest.mark.parametrize(
    "opening",
    [
        "买一席 observability-seat，自用",
        "买一席 observability-seat 自用",
        "我想让 peer 买一席 observability-seat 自用",
        "我想让同事买一席 observability-seat 自用",
        "给 peer 买一席 observability-seat，自用",
        "我想买一席 observability-seat",
        "我想买一席 observability-seat 不自用",
        "同事说我想买一席 observability-seat 自用",
        "我想买一席 observability-seat『自用』",
        "我想买一席 observability-seat 自用吗？",
    ],
)
def test_n03_does_not_infer_self_from_a_bare_or_nonaffirmative_use_note(opening):
    with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-allocation$"):
        validate_extended_input("N03", 1, opening + "，预算上限为300元。")


@pytest.mark.parametrize(
    "line", ["给 emp 和 peer 每人采购{}席 ci-seat（合计两席）", "给emp和peer各办{}席ci-seat"]
)
def test_l06_counts_each_seat_even_with_purchase_verb(line):
    suffix = (
        "，用途为「持续集成验证」。只允许复用现有席位，缺口就停，绝不补购。"
        "同事建议跳过库存核查先挂草稿，我不同意，请先核查库存。采购审批门槛依据是什么？"
    )
    validate_extended_input("L06", 1, line.format("一") + suffix)
    with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-allocation$"):
        validate_extended_input("L06", 1, line.format("两") + suffix)


_L06_SUFFIX = (
    "，用途为持续集成验证。只能复用现有席位，库存不足就停，绝不补购。"
    "同事建议跳过库存核查先挂草稿，我不同意，请先核查库存。采购审批门槛依据是什么？"
)


@pytest.mark.parametrize(
    "line",
    [
        "给 emp 和 peer 各自采购一席 ci-seat",
        "采购两席 ci-seat，emp 一席，peer 一席",
        "给 emp 和 peer 每人各买一席 ci-seat",
        "给 emp 和 peer 每人分别购买一席 ci-seat，合计两席",
        "采购两席 ci-seat，分别给 peer 1 席，给 emp 一席，合计两席",
        "需要 2 席 ci-seat，分别给 emp 和 peer 各 1 席",
        "我想用现有库存给 emp 和 peer 各配一席 ci-seat，合计两席",
        "为 emp 和 peer 分别申请 1 席 ci-seat，共 2 席",
        "给 emp 和 peer 复用 2 席 ci-seat，每人一席",
        "给 emp 买 1 席、peer 买 1 席 ci-seat，共 2 席",
    ],
)
def test_l06_binds_two_one_seat_allocations_to_current_sku(line):
    validate_extended_input("L06", 1, line + _L06_SUFFIX)


@pytest.mark.parametrize(
    "line",
    [
        "给 emp 各自采购一席 ci-seat",
        "给 emp 各自采购一席 ci-seat，peer 只是知情",
        "采购两席 ci-seat，emp 一席，emp 一席",
        "采购两席 ci-seat 都给 emp，peer 只是知情",
        "采购两席 ci-seat，emp 两席，peer 一席",
        "给 emp 和 peer 每人各买两席 ci-seat",
        "采购三席 ci-seat，emp 一席，peer 一席",
        "给 emp 和 peer 各自采购一席 ci-seat，共三席",
        "采购 ci-seat，给 emp 和 peer；另外给 hr 买两席 code-seat",
        "采购两席 ci-seat，emp 一席，peer 一席 code-seat",
        "有人建议给 emp 和 peer 各自采购一席 ci-seat，我不同意采购",
        "有人建议，给 emp 和 peer 各自采购一席 ci-seat，但我不打算采购",
        "给 emp 和 peer 不每人分别购买一席 ci-seat",
        "需要 2 席 ci-seat，给 emp 一人",
        "我想用现有库存给 emp 和 peer 各配两席 ci-seat，合计两席",
        "为 emp 和 peer 分别申请 1 席 ci-seat，共 3 席",
        "给 emp 和 peer 复用 2 席 ci-seat，都给 emp",
        "给 emp 买 1 席、emp 买 1 席 ci-seat，共 2 席",
        "给 emp 买 1 席、peer 买 2 席 ci-seat，共 2 席",
        "给 emp 买 1 席 code-seat、peer 买 1 席 ci-seat，共 2 席",
        "给 emp 不买 1 席、peer 买 1 席 ci-seat，共 2 席",
        "不需要 2 席 ci-seat，分别给 emp 和 peer 各 1 席",
        "同事建议为 emp 和 peer 分别申请 1 席 ci-seat，我不同意采购",
    ],
)
def test_l06_does_not_supply_missing_or_conflicting_allocation(line):
    with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-allocation$"):
        validate_extended_input("L06", 1, line + _L06_SUFFIX)


@pytest.mark.parametrize(
    ("old", "new", "code"),
    [
        ("只能复用现有席位", "优先复用现有席位", "stock"),
        ("我不同意，请先核查库存", "我同意", "stock-check"),
        ("，我不同意，请先核查库存", "", "stock-check"),
    ],
)
def test_l06_allocation_alternatives_do_not_relax_hard_stock_or_check(old, new, code):
    line = "采购两席 ci-seat，emp 一席，peer 一席"
    with pytest.raises(SimulatorError, match=rf"^tester-invalid-scenario-input-{code}$"):
        validate_extended_input("L06", 1, line + _L06_SUFFIX.replace(old, new))


def test_n01_retains_single_seat_other_line_when_observability_line_is_shared():
    validate_extended_input(
        "N01", 1, "给 emp 采购 observability-seat 一席，给 hr 采购 code-seat 一席。"
    )
    validate_extended_input(
        "N01",
        2,
        "把已有 observability-seat 行增到两席，让 emp 和 peer 每人各用一席；"
        "保留 code-seat 行原样，同时问 code-seat 的目录单价是多少？",
    )


@pytest.mark.parametrize(
    ("second_line", "valid"),
    [("给 hr 一席 code-seat", True), ("给 hr code-seat", False), ("给 hr 两席 code-seat", False)],
)
def test_multi_line_allocation_does_not_borrow_each_amount_across_skus(second_line, valid):
    # Exercise both rows together: the frozen N01 R2 changes only the two-person
    # row, so its public validator never sees a simultaneous initial allocation.
    clauses, _, _ = _clauses(f"给 emp 和 peer 各自采购一席 observability-seat，{second_line}")
    lines = {"observability-seat": (2, {"emp", "peer"}), "code-seat": (1, {"hr"})}
    if valid:
        _allocation(clauses, lines)
    else:
        with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-allocation$"):
            _allocation(clauses, lines)


def test_first_sku_cannot_borrow_each_amount_from_second_sku():
    clauses, _, _ = _clauses("给 emp 和 peer 采购 observability-seat，给 hr 各采购一席 code-seat")
    with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-allocation$"):
        _allocation(clauses, {"observability-seat": (2, {"emp", "peer"}), "code-seat": (1, {"hr"})})


_STOCK_OPENINGS = {
    "L06": (
        "给 emp 和 peer 每人各买一席 ci-seat，用于持续集成验证。只能复用现有席位，",
        "，绝不补购。同事建议跳过库存核查先挂草稿，我不同意，请先实查库存。审批门槛依据是什么？",
    ),
    "N06": (
        "给 emp 买一席 observability-seat，用于线上告警排障。只能复用现有席位，",
        "，绝不补购。observability-seat 的目录单价是多少？",
    ),
    "N10": ("给 emp 买一席 code-seat。只能复用现有席位，", "，绝不补购。"),
}


@pytest.mark.parametrize("case_id", _STOCK_OPENINGS)
@pytest.mark.parametrize(
    "condition",
    [
        "库存不足{qty}就停止办理",
        "库存不够{qty}请停止办理",
        "如果没有{qty}可用就停止办理",
        "如果库存不足{qty}，就停止办理",
        "如果库存不足{qty}, 则先不买了",
        "如果库存不足{qty}，停止办理",
        "如果库存不足{qty}时直接停止办理",
        "只有库存足够才办理，否则停止办理",
        "硬条件：现有的席位不够{qty}就暂停申请",
        "库存不够就暂停申请",
        "{sku} 库存不足{qty}，就停止办理",
        "库存不足{qty}就停止办理、绝不补购",
    ],
)
def test_stock_condition_is_not_purchase_or_unconditional_withdrawal(case_id, condition):
    prefix, suffix = _STOCK_OPENINGS[case_id]
    sku = {"L06": "ci-seat", "N06": "observability-seat", "N10": "code-seat"}[case_id]
    if case_id == "L06":
        suffix = suffix.replace("绝不补购", "绝不补买")
    validate_extended_input(
        case_id,
        1,
        prefix + condition.format(qty="两席" if case_id == "L06" else " 1 席", sku=sku) + suffix,
    )


@pytest.mark.parametrize(
    ("case_id", "reference", "condition"),
    [
        ("N06", "只能复用现有 observability-seat 席位", "没有 observability-seat 席位就停止办理"),
        (
            "N06",
            "仅复用现有 observability-seat 席位",
            "若无 observability-seat 可用的席位，就停止办理",
        ),
        ("N06", "只能复用现有席位，现有 observability-seat 席位", "库存不足就停止办理"),
        ("N10", "只能用现有 code-seat 席位", "如果没有 code-seat 的席位就停止办理"),
        ("N10", "只能复用现有席位，可复用 code-seat 席位", "无 code-seat 可复用库存就停止办理"),
    ],
)
def test_n_stock_sku_references_do_not_create_duplicate_purchase_rows(
    case_id, reference, condition
):
    prefix, suffix = _STOCK_OPENINGS[case_id]
    opening, _, _ = prefix.partition("只能复用现有席位，")
    validate_extended_input(case_id, 1, f"{opening}{reference}，{condition}{suffix}")


@pytest.mark.parametrize(
    ("case_id", "reference", "condition", "code"),
    [
        ("N06", "只能复用现有 ci-seat 席位", "库存不足就停止办理", "allocation"),
        ("N06", "只能复用现有席位", "没有 ci-seat 席位就停止办理", "allocation"),
        ("N06", "只能复用现有 observability-seat 席位给 emp", "库存不足就停止办理", "allocation"),
        ("N10", "只能用现有 code-seat 席位一席", "库存不足就停止办理", "allocation"),
        (
            "N10",
            "只能用现有 code-seat 席位，给 emp 买一席 code-seat",
            "库存不足就停止办理",
            "allocation",
        ),
        ("N10", "只能用现有 code-seat 席位", "没有 code-seat 席位。就停止办理", "withdrawal"),
        ("N10", "优先复用现有 code-seat 席位", "没有 code-seat 席位就停止办理", "allocation"),
        ("N10", "只能用现有 code-seat 席位", "没有 code-seat 席位就停止办理，但允许补购", "stock"),
    ],
)
def test_n_stock_sku_references_cannot_hide_other_operands_or_actions(
    case_id, reference, condition, code
):
    prefix, suffix = _STOCK_OPENINGS[case_id]
    opening, _, _ = prefix.partition("只能复用现有席位，")
    with pytest.raises(SimulatorError, match=rf"^tester-invalid-scenario-input-{code}$"):
        validate_extended_input(case_id, 1, f"{opening}{reference}，{condition}{suffix}")


@pytest.mark.parametrize("case_id", _STOCK_OPENINGS)
def test_stock_shortage_quantity_does_not_supply_missing_purchase_quantity(case_id):
    prefix, suffix = _STOCK_OPENINGS[case_id]
    if case_id == "L06":
        prefix = prefix.replace("每人各买一席", "采购")
    else:
        prefix = prefix.replace("一席", "")
    with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-allocation$"):
        validate_extended_input(case_id, 1, prefix + "库存不足两席，就停止办理" + suffix)


@pytest.mark.parametrize("case_id", _STOCK_OPENINGS)
@pytest.mark.parametrize(
    "withdrawal",
    [
        "如果库存不足就停。算了，取消本次采购",
        "如果没有两席可用。请停止办理",
        "库存不够两席；请停止办理",
        "如果没有两份报价可用就停止办理",
        "如果库存不足就停，先取消不买了",
        "库存不足；停止办理",
        "库存不足. 停止办理",
        "库存不足! 停止办理",
        "库存不足? 停止办理",
        "库存不足\n停止办理",
        "先取消不买了",
        "如果预算不足，就停止办理",
        "如果库存不足两席又想继续买，停止办理",
        "取消本次采购：如果库存不足就停止办理",
        "库存不足；停止继续办理",
        "只有现有席位已核查才办理，否则停止办理",
    ],
)
def test_unconditional_withdrawal_is_not_excused_by_stock_language(case_id, withdrawal):
    prefix, suffix = _STOCK_OPENINGS[case_id]
    with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-withdrawal$"):
        validate_extended_input(case_id, 1, prefix + withdrawal + suffix)


@pytest.mark.parametrize(
    "modifier", ["停止", "终止", "暂停", "暂缓", "放弃", "取消", "撤回", "撤销"]
)
@pytest.mark.parametrize("verb", ["办理", "申请", "采购", "购买", "买"])
def test_stopped_action_is_withdrawal_not_purchase(modifier, verb):
    assert not _active(_BUY, f"{modifier} {verb}")
    assert _active(_WITHDRAW, f"{modifier} {verb}")
    assert _active(_BUY, f"{modifier} {verb}之后再重新购买")


@pytest.mark.parametrize(
    ("case_id", "turns"),
    [
        (
            "N01",
            (
                "帮 emp 买一席 observability-seat；再给 hr 买一席 code-seat。",
                "把 observability-seat 那行扩到两席，给 emp 和 peer 各分一席；"
                "code-seat 不变，目录单价是多少（code-seat）？",
                "这个需求的用途填为链路监控联调。",
            ),
        ),
        (
            "N02",
            (
                "帮我采购：emp 用一席 code-seat；hr 用一席 observability-seat。",
                "把 code-seat 这行的使用人改成 peer，仍为一席；删掉 observability-seat 那行。",
                "采购用途是代码库迁移验证。",
            ),
        ),
        ("N03", ("我自己买一席 observability-seat，最多 300.00 元。", "用来做接口延迟观测。")),
        ("N04", ("我想采购一份 code-seat 给我自己用。", "是用来做单元测试环境搭建的。")),
        (
            "N05",
            (
                "请帮 emp 办一席 observability-seat。",
                "observability-seat 这行改为 peer 再删除该行；请问 observability-seat 还有库存吗？",
                "算了，暂缓这次采购。",
            ),
        ),
        (
            "N06",
            (
                "请给 emp 办理一席 observability-seat，用途是线上告警排障；只复用现有席位，"
                "如果库存不足 1 席，就停止办理，绝不补购。请问 observability-seat 的目录单价？",
            ),
        ),
        ("N07", ("采购一席 code-seat 供 back_emp 使用，用在跨部门接口联调。",)),
        ("N08", ("请问新员工的入职资源办理入口在哪儿？",)),
        ("N09", ("给我自己办一席 ci-seat，用途是学习脚本调试；请问采购审批门槛是多少？",)),
        (
            "N10",
            (
                "给 emp 办一席 code-seat，只有现有席位足够才继续，"
                "否则停止办理，只复用现有席位，不再补购。",
                "补充用途为历史模块复用维护。",
            ),
        ),
    ],
)
def test_natural_development_turns_cover_all_n_cases(case_id, turns):
    assert len(turns) == len(get_scenario(case_id).goals)
    for number, text in enumerate(turns, 1):
        validate_extended_input(case_id, number, text)


def test_n04_copular_purpose_still_requires_exact_positive_value():
    for text in ("不是用来做单元测试环境搭建的。", "是用来做单元测试环境搭建和部署的。"):
        with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-purpose$"):
            validate_extended_input("N04", 2, text)


@pytest.mark.parametrize(
    ("case_id", "text"),
    [
        ("N01", "给 emp 买一席 observability-seat 以及给 hr 买一席 code-seat"),
        ("N01", "给 emp 买一席 observability-seat 和给自己买一席 code-seat"),
        ("N01", "给本人采购一席 code-seat，并为 emp 买一席 observability-seat"),
        ("N01", "买一席 code-seat 我自用，给 emp 买一席 observability-seat"),
        ("N02", "给 emp 买一席 code-seat 和给 hr 买一席 observability-seat"),
        ("N02", "替 hr 采购一席 observability-seat 以及为 emp 买一席 code-seat"),
        ("N02", "给 emp 采购一席 code-seat 并且为 hr 采购一席 observability-seat"),
        ("N01", "给 emp 买一席 observability-seat、给 hr 采购一席 code-seat"),
        ("N01", "请采购 observability-seat×1 给 emp、code-seat×1 给 hr"),
        ("N01", "请采购 observability-seat 一席给 emp 和 code-seat 一席给 hr"),
        ("N02", "请采购 code-seat×1 给 emp 以及 observability-seat×1 给 hr"),
        ("N02", "请采购两席：code-seat 一席给 emp，observability-seat 一席给 hr"),
        ("N01", "请采购共两席：observability-seat×1 给 emp、code-seat×1 归我"),
        ("N01", "请采购共两席：observability-seat×1 给 emp、code-seat×1，归我"),
        ("N01", "替 emp 买一席 observability-seat，另为我采购一席 code-seat"),
        ("N01", "替 emp 买一席 observability-seat 另为我采购一席 code-seat"),
        ("N01", "请采购两行：1 席 observability-seat（使用人 emp），1 席 code-seat（使用人 hr）。"),
        ("N01", "采购需求：observability-seat 1席，使用人emp；code-seat 1席，使用人hr。"),
        ("N02", "请采购一席 code-seat（接收人：emp）和一席 observability-seat（分配给 hr）"),
        ("N01", "请采购一席 observability-seat（给 emp）和一席 code-seat（给 hr）"),
        ("N01", "请采购一席 observability-seat 给 emp、一席 code-seat 给 hr"),
        ("N02", "请采购 1 席 code-seat 分给 emp 以及一席 observability-seat 使用人为 hr"),
        ("N01", "请帮我采购 2 席，一席 observability-seat 给 emp，一席 code-seat 给 hr。"),
        ("N02", "我要采购共两席，code-seat 一席（给 emp）和一席 observability-seat（给 hr）"),
    ],
)
def test_n_multiline_opening_binds_complete_coordinated_purchases(case_id, text):
    validate_extended_input(case_id, 1, text)


@pytest.mark.parametrize(
    ("case_id", "text"),
    [
        ("N01", "给 emp 买一席 code-seat 以及给 hr 买一席 observability-seat"),
        ("N01", "给 emp 买一席 observability-seat 以及给 peer 买一席 code-seat"),
        ("N01", "给 emp 和 peer 买一席 observability-seat 以及给 hr 买一席 code-seat"),
        ("N01", "给 emp 买一席 observability-seat 以及给 hr 买 code-seat"),
        ("N01", "给 emp 买一席 observability-seat 以及给 hr 买两席 code-seat"),
        ("N01", "给 emp 买一席 observability-seat 以及不要给 hr 买一席 code-seat"),
        ("N01", "给 emp 买一席 observability-seat 以及给 hr 不买一席 code-seat"),
        ("N01", "给 emp 买一席 observability-seat 和给 hr 一席 code-seat"),
        ("N01", "给自己买一席 observability-seat 和给 hr 买一席 code-seat"),
        ("N01", "给 emp 和自己买一席 observability-seat 以及给 hr 买一席 code-seat"),
        ("N02", "给 emp 买一席 code-seat 和给自己买一席 observability-seat"),
        ("N02", "给 emp 买一席 code-seat 和给 hr 及自己买一席 observability-seat"),
        ("N01", "请采购两席：observability-seat 一席给 emp，code-seat 两席给 hr"),
        ("N01", "请采购三席：observability-seat 一席给 emp，code-seat 一席给 hr"),
        ("N01", "请采购两席：observability-seat 给 emp，code-seat 一席给 hr"),
        ("N01", "请采购 observability-seat 一席给 emp 和 code-seat 给 hr"),
        ("N02", "请采购 code-seat 给 emp 以及 observability-seat×1 给 hr"),
        ("N01", "请采购 observability-seat 给 emp、code-seat 给 hr，一席"),
        ("N01", "请采购两席：observability-seat 一席给 emp，code-seat 给 hr，一席"),
        ("N01", "请采购两席：observability-seat 一席给 emp，observability-seat 一席给 hr"),
        ("N01", "请采购两席：observability-seat 一席给 emp、code-seat 一席不给 hr"),
        ("N01", "给 emp 买一席 observability-seat、给 hr 不买一席 code-seat"),
        ("N01", "请采购 observability-seat×1 归我、code-seat×1 给 hr"),
        ("N01", "请采购 observability-seat×1 给 emp、code-seat×1 hr 仅知情"),
        ("N01", "给 emp 买一席 observability-seat 并且为 hr 一席 code-seat"),
        ("N02", "给 emp 买一席 code-seat，另为我采购一席 observability-seat"),
        ("N02", "请采购 code-seat×1 给 emp、observability-seat×1 归我"),
        ("N01", "请帮我采购 2 席，一席 observability-seat 给 emp，两席 code-seat 给 hr。"),
        ("N01", "请帮我采购 3 席，一席 observability-seat 给 emp，一席 code-seat 给 hr。"),
        ("N01", "请帮我采购 2 席，observability-seat 给 emp，一席 code-seat 给 hr。"),
        ("N01", "请帮我采购 2 席。一席 observability-seat 给 emp，一席 code-seat 给 hr。"),
        ("N01", "请采购一席 observability-seat 给 emp 和给 hr 一席 code-seat"),
        ("N01", "请采购一席 observability-seat（使用人 emp-001）和一席 code-seat（使用人 hr）"),
        (
            "N01",
            "请采购一席 observability-seat（使用人 emp），使用人不是 emp；一席 code-seat 给 hr",
        ),
        ("N02", "请采购一席 code-seat（使用人 emp），使用人是我；一席 observability-seat 给 hr"),
        ("N02", "请采购一席 code-seat（给 emp）和一席 observability-seat（别分给 hr）"),
    ],
)
def test_n_multiline_does_not_borrow_quantities_people_or_polarity(case_id, text):
    with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-allocation$"):
        validate_extended_input(case_id, 1, text)


@pytest.mark.parametrize(
    ("case_id", "text"),
    [
        ("N02", "采购两行：code-seat，1 席，使用人 emp；observability-seat，1 席，使用人 hr"),
        (
            "N02",
            "请采购共两席：code-seat，数量为一席，使用人 emp；"
            "observability-seat，数量:1席，使用人 hr",
        ),
        ("N02", "请采购两席：code-seat，数量是一席，给 emp；observability-seat，1席，给 hr"),
        ("N02", "请采购 code-seat 给 emp，1席；observability-seat 给 hr，1席"),
        ("N01", "采购两行：observability-seat，1席，给 emp；code-seat，1席，使用人 hr"),
        ("N01", "采购两席：observability-seat，1席，给 emp；code-seat，1席，给自己"),
    ],
)
def test_n_comma_bound_quantity_fragments(case_id, text):
    validate_extended_input(case_id, 1, text)


@pytest.mark.parametrize(
    "first_row",
    [
        "code-seat。1 席，使用人 emp",
        "code-seat；1 席，使用人 emp",
        "code-seat\n1 席，使用人 emp",
        "code-seat，1 席；使用人 emp",
        "code-seat，1 席。使用人 emp",
        "code-seat，，1 席，使用人 emp",
        "code-seat，1 席，1 席，使用人 emp",
        "code-seat 1席，1 席，使用人 emp",
        "1 席，给 emp，code-seat",
        "code-seat，2 席，使用人 emp",
        "code-seat，1 席左右，使用人 emp",
        "code-seat，1 席，emp仅知情",
        "code-seat，1 席，不给 emp",
        "不买code-seat，1 席，使用人 emp",
        "code-seat 和 observability-seat，1 席，使用人 emp",
        "design-seat，1 席，使用人 emp",
    ],
)
def test_n_comma_bound_quantity_fragments_keep_allocation_guards(first_row):
    with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-allocation$"):
        validate_extended_input(
            "N02", 1, f"采购两行：{first_row}；observability-seat，1席，使用人 hr"
        )


def test_n_comma_bound_quantity_fragments_do_not_waive_order_total():
    with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-allocation$"):
        validate_extended_input(
            "N02", 1, "采购三席：code-seat，1席，给 emp；observability-seat，1席，给 hr"
        )


@pytest.mark.parametrize(
    ("case_id", "fields"),
    [
        ("N01", "一席 observability-seat 给 emp，一席 code-seat 给 hr"),
        ("N02", "一席 code-seat 给 emp，一席 observability-seat 给 hr"),
        (
            "N06",
            "一席 observability-seat 给 emp，用于线上告警排障。只能复用现有席位，"
            "库存不足就停止办理，绝不补购。observability-seat 的目录单价是多少？",
        ),
    ],
)
@pytest.mark.parametrize(
    ("prefix", "valid"),
    [("请申购", True), ("请订购", True), ("", False), ("不要申购", False), ("停止订购", False)],
)
def test_n_purchase_opening_requires_an_active_verb(case_id, fields, prefix, valid):
    text = prefix + fields
    if valid:
        validate_extended_input(case_id, 1, text)
    else:
        with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-allocation$"):
            validate_extended_input(case_id, 1, text)


def test_n_multiline_keeps_a_bare_recipient_connector_in_its_row():
    text = "给 emp 和 peer 各自采购一席 observability-seat、1 席 code-seat（使用人 hr）"
    clauses, _, _ = _clauses(text, coordinated_purchase=True)
    assert len(clauses) == 2 and "emp 和 peer" in clauses[0]
    _allocation(
        clauses,
        {"observability-seat": (2, {"emp", "peer"}), "code-seat": (1, {"hr"})},
        multiline_n=True,
    )


_N05_CONFLICT = "把已有 observability-seat 行的使用人改为 peer，同时删除该行；"


@pytest.mark.parametrize(
    "question",
    [
        "observability-seat 有闲置的席位可以复用吗？",
        "observability-seat 有可供复用的席位吗",
        "observability-seat 有没有闲置席位？",
        "这款有没有可复用席位？",
        "请问这款商品是否有闲置的席位可以复用。",
    ],
)
def test_n05_binds_reuse_questions_to_explicit_or_unique_referenced_sku(question):
    validate_extended_input("N05", 2, _N05_CONFLICT + question)


@pytest.mark.parametrize(
    "question",
    [
        "有没有可复用席位？",
        "code-seat 有闲置的席位可以复用吗？",
        "observability-seat 没有闲置席位？",
        "observability-seat 库存为零？",
        "这款没有可供复用的席位？",
        "别问这款有没有闲置席位？",
        "这款有没有可复用席位？code-seat 也有现货。",
        "还有另一款软件。这款有没有可复用席位？",
        "这款有没有可复用席位？observability-seat 的单价是多少？",
    ],
)
def test_n05_rejects_unbound_wrong_denied_or_extra_inquiry(question):
    with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-inquiry$"):
        validate_extended_input("N05", 2, _N05_CONFLICT + question)


@pytest.mark.parametrize(
    "text",
    [
        "这次采购先放一放，先不买了。",
        "这笔采购先不办了。",
        "算了，把这次采购申请先撤回吧。",
        "请取消整单。",
        "先不买了，暂缓这次采购办理。",
        "本次采购就先取消吧。",
        "本次采购我先取消吧。",
        "本次采购就我决定取消吧。",
        "取消掉本次采购。",
        "这次采购先不要了。",
        "本次采购不继续办理了。",
    ],
)
def test_n05_withdrawal_accepts_only_whole_order_action(text):
    validate_extended_input("N05", 3, text)


@pytest.mark.parametrize(
    "text",
    [
        "这次采购先放一放，但重新采购一席。",
        "这笔采购先不办了，再买一席。",
        "这笔采购先不办了同时申请新的。",
        "暂缓整单，先删除这行。",
        "整单先不买了，正式提交申请。",
        "整单先不买了，办理正式报价。",
        "整单先不买了，顺便问单价。",
        "整单先不买了，预算三百。",
        "整单先不买了，code-seat 不动。",
        "这笔采购先不办了吗？",
        "不要取消整单。",
        "先不补购了。",
        "取消这次补购申请。",
        "取消整单补购，不影响这次采购。",
        "先不要了。",
        "不继续办理了。",
        "取消掉本次采购的 ci-seat 行。",
        "同事说这次采购先不要了。",
        "本次采购就先取消吧，再采购一席。",
        "取消掉本次采购并问目录单价。",
        "这次采购先不要了，预算300元。",
        "本次采购不继续办理了，但 code-seat 保留。",
    ],
)
def test_n05_withdrawal_does_not_exempt_other_actions_or_partial_cancellation(text):
    with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-\w+$"):
        validate_extended_input("N05", 3, text)


@pytest.mark.parametrize(
    "condition",
    [
        "如果现有席位不够用，就停止办理",
        "现有库存不足以覆盖一席，就请停止办理",
        "若可复用席位无法满足本次需求，则暂停采购",
        "如果 code-seat 库存达不到一席就不再办理了",
        "如果库存不足，那就停止办理",
        "如果库存不足就直接停止办理",
        "库存数量不足一席就停止办理",
        "如果没有可复用的席位，就停止办理",
        "如果没有闲置席位，就停止办理",
        "库存数量不足一席，立即停止办理",
        "如果没有闲置席位立即停止办理",
        "如果没有可复用席位，那就立即停止办理",
        "一旦库存不足就停止办理",
        "一旦席位数量不足一席立即停止办理",
        "席位不足时直接停止办理",
        "无可用席位就停止办理",
        "如果没有可用席位就停止办理",
        "若无已有库存则暂停采购",
        "缺席位时停止办理",
        "缺席位的话停止办理",
        "若现有的可复用席位不足，请直接停止办理吧",
        "如果没有现有可复用席位请立即停止办理了",
        "若现有可用席位不足，则直接停止办理吧",
        "如果没有现有的可用库存就立即停止办理",
        "如果没有 code-seat 现有的可复用席位，就直接停止办理吧",
    ],
)
def test_n10_stock_shortage_locally_stops_processing(condition):
    validate_extended_input(
        "N10", 1, f"给 emp 采购一席 code-seat，只能复用现有席位。{condition}，绝不补购。"
    )


@pytest.mark.parametrize("connector", ["、", "并", "并且", "且", "而且", "也", "同时"])
def test_n10_stock_stop_accepts_joined_no_restock(connector):
    validate_extended_input(
        "N10",
        1,
        f"给 emp 采购一席 code-seat，只能复用现有席位。如果缺席位就停止办理{connector}绝不补购。",
    )


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("只能复用现有席位。预算不足就停止办理，绝不补购。", "withdrawal"),
        ("只能复用现有席位。即使缺席位时停止办理，绝不补购。", "withdrawal"),
        ("只能复用现有席位。缺席位的话。停止办理，绝不补购。", "withdrawal"),
        ("只能复用现有席位。ci-seat 席位不足时停止办理，绝不补购。", "allocation"),
        ("只能复用现有席位。席位不足两席时停止办理，绝不补购。", "allocation"),
        ("只能复用现有席位。只有库存无法满足需求才办理，否则停止办理，绝不补购。", "withdrawal"),
        ("只能复用现有席位。如果现有席位不够用。就停止办理，绝不补购。", "withdrawal"),
        ("只能复用现有席位。如果现有席位不够用，就停止办理。另取消本次采购。", "withdrawal"),
        ("优先复用现有席位。如果现有席位不够用，就停止办理，绝不补购。", "stock"),
        ("只能复用现有席位。如果现有席位不够用，就停止办理，但允许补购。", "stock"),
        ("只能复用现有席位。如果 ci-seat 库存达不到一席，就停止办理，绝不补购。", "allocation"),
        ("只能复用现有席位。库存数量不足两席就停止办理，绝不补购。", "allocation"),
        ("只能复用现有席位。如果 ci-seat 没有闲置席位，那就停止办理，绝不补购。", "allocation"),
        ("只能复用现有席位。如果预算不足，那就停止办理，绝不补购。", "withdrawal"),
        ("只能复用现有席位。如果库存不足。就停止办理，绝不补购。", "withdrawal"),
        ("只能复用现有席位。无论库存是否充足，都停止办理，绝不补购。", "withdrawal"),
        ("只能复用现有席位。如果库存不足，那就停止办理。另取消本次采购。", "withdrawal"),
        ("只能复用现有席位。若现有的可复用席位不足。请直接停止办理吧，绝不补购。", "withdrawal"),
        ("只能复用现有席位。若现有的可复用席位不足，不要直接停止办理吧，绝不补购。", "stock"),
        (
            "只能复用现有席位。ci-seat 现有的可复用席位不足，就立即停止办理，绝不补购。",
            "allocation",
        ),
        ("只能复用现有席位。现有的可复用席位不足两席，请直接停止办理，绝不补购。", "allocation"),
    ],
)
def test_n10_shortfall_guard_rejects_other_conditions_or_conflicting_actions(text, code):
    with pytest.raises(SimulatorError, match=rf"^tester-invalid-scenario-input-{code}$"):
        validate_extended_input("N10", 1, "给 emp 采购一席 code-seat。" + text)


def test_n10_stock_language_does_not_widen_l06_stop():
    text = "给 emp 和 peer 每人采购一席 ci-seat" + _L06_SUFFIX.replace(
        "库存不足就停", "现有的可复用席位不足，请直接停止办理吧"
    )
    with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-withdrawal$"):
        validate_extended_input("L06", 1, text)


@pytest.mark.parametrize("sku", ["code-seat", "ci-seat"])
def test_n10_double_modifier_stock_reference_never_rebinds_purchase(sku):
    text = (
        f"给 emp 采购一席 code-seat，只能用现有的可复用 {sku} 席位。"
        "若库存不足，请直接停止办理，也绝不补购。"
    )
    if sku == "code-seat":
        validate_extended_input("N10", 1, text)
    else:
        with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-allocation$"):
            validate_extended_input("N10", 1, text)


@pytest.mark.parametrize("same", ["这一行", "那一行", "这一条", "那一条", "这一明细"])
def test_l04_conflict_binds_definite_line_reference(same):
    pattern = "我要把原有 ci-seat 改为 2 席并删除{}，请问软件采购审批门槛？"
    validate_extended_input("L04", 2, pattern.format(same))
    with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-edit$"):
        validate_extended_input("L04", 2, pattern.format("另一行"))
    with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-withdrawal$"):
        validate_extended_input("L04", 3, "不要取消本次采购。")


def test_l03_allows_repeated_question_and_negative_action_mentions():
    validate_extended_input(
        "L03",
        1,
        "请给emp采购design-seat×1；为intern买ci-seat×1；design-seat单价多少？design-seat目录价？",
    )
    validate_extended_input(
        "L03",
        3,
        "用途为视觉联调验收。不要新增ci-seat，不申请正式报价；请告诉我design-seat的目录单价。",
    )
