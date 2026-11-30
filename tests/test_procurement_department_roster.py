from copy import deepcopy

import pytest
from core.assistant import procurement_dialogue as dialogue

CATALOG = [
    {"item_id": "design-seat", "name": "设计协作席位"},
    {"item_id": "ci-seat", "name": "持续集成席位"},
]
DIRECTORY = {
    "department_id": "front",
    "items": [
        {"id": "emp", "display_name": "李雷", "department_id": "front"},
        {"id": "peer", "display_name": "王芳", "department_id": "front"},
        {"id": "lead", "display_name": "韩梅", "department_id": "front"},
        {"id": "external", "display_name": "外部张三", "department_id": "back"},
    ],
    "department_employee_ids": ["emp", "peer"],
}


def turn(text, previous=None, *, directory=DIRECTORY):
    return dialogue.apply_procurement_turn(
        text, previous, catalog=CATALOG, directory=directory, subject_id="lead"
    )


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
