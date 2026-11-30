"""First-person references resolve only to the authorized speaker."""

import pytest
from core.assistant.procurement_dialogue import apply_procurement_turn, revocation_kind

CATALOG = [{"item_id": "ci-seat", "name": "持续集成席位"}]


@pytest.mark.parametrize("department, expected", [("front", ["emp"]), ("back", [])])
@pytest.mark.parametrize("recipient", ["我自己", "我本人", "本人"])
def test_self_reference_cannot_be_captured_by_a_directory_display_name(
    department, expected, recipient
):
    directory = {
        "department_id": "front",
        "items": [
            {"id": "emp", "department_id": department},
            {"id": "peer", "display_name": recipient, "department_id": "front"},
        ],
    }
    state = apply_procurement_turn(
        f"给{recipient}留一席持续集成席位，用来跑构建。",
        {},
        catalog=CATALOG,
        directory=directory,
        subject_id="emp",
        started=True,
    )
    assert state["lines"][0]["assignee_ids"] == expected
    assert (state.get("pending_question") == "assignees_unmatched") is (not expected)


def test_use_for_edit_keeps_item_quantity_assignees_and_explicit_budget():
    directory = {"department_id": "front", "items": [{"id": "emp", "department_id": "front"}]}

    def edit(text, previous):
        return apply_procurement_turn(
            text, previous, catalog=CATALOG, directory=directory, subject_id="emp", started=True
        )

    before = edit("帮我采购 1 席持续集成席位给我用，用于构建，预算 100 元。", {})
    assert before["budget_cents"] == 10000 and before["purpose"] == "构建"
    updated = edit("就用来跑预发布构建，55 块这个价我记下了。先别提交。", before)
    assert updated == {**before, "purpose": "跑预发布构建"}
    assert edit("先别送审批。", updated) == updated
    assert revocation_kind("不用继续办。") == "purchase"
