from types import SimpleNamespace

import pytest
from core.assistant.procurement_goal import project_goal
from core.errors import ApprovalError


def goal(**fields):
    return SimpleNamespace(
        quantity_text="两位",
        purpose_text="设计工具",
        people=fields.pop("people", []),
        items=fields.pop("items", ["e1.0"]),
        **fields,
    )


def test_literal_goal_uses_only_authorized_handles():
    result = project_goal(
        goal(),
        "procurement",
        {"content": "为两位同事准备设计工具"},
        {"e1.0": {"kind": "item", "data": {"item_id": "design-seat"}}},
    )
    assert result == {
        "quantity": 2,
        "purpose": "设计工具",
        "item_ids": ["design-seat"],
        "assignee_ids": [],
        "requires_user_selection": True,
    }


@pytest.mark.parametrize(
    "mention,complete,expected",
    [
        ("hr和emp", True, ["emp"]),
        ("back_emp", True, []),
        ("emp-back", True, []),
        ("emp", False, []),
    ],
)
def test_procurement_assignee_ids_match_whole_tokens_after_resolution(mention, complete, expected):
    person = {"kind": "person", "data": {"person_id": "emp", "display_name": "同事甲"}}
    result = project_goal(
        goal(people=["e2.0"]),
        "procurement",
        {"content": f"为两位同事准备设计工具，使用人是：{mention}"},
        {"e1.0": {"kind": "item", "data": {"item_id": "design-seat"}}, "e2.0": person},
        {"e2.0": {"complete": complete, "items": [person]}},
    )
    assert result["assignee_ids"] == expected


@pytest.mark.parametrize(
    "business,text,sources",
    [
        ("offboarding", "为两位同事准备设计工具", {}),
        ("procurement", "为一位同事准备设计工具", {}),
        ("procurement", "为两位同事准备设计工具", {}),
        ("procurement", "为两位同事准备设计工具", {"e1.0": {"kind": "person", "data": {}}}),
    ],
)
def test_unproven_spans_and_handles_rejected(business, text, sources):
    with pytest.raises(ApprovalError):
        project_goal(goal(), business, {"content": text}, sources)


@pytest.mark.parametrize(
    "quantity_text,expected",
    [
        ("一套", 1),
        ("两份", 2),
        ("三套", 3),
    ],
)
def test_quantity_units_tao_and_fen_accepted(quantity_text, expected):
    result = project_goal(
        SimpleNamespace(
            quantity_text=quantity_text,
            purpose_text="测试用途",
            people=[],
            items=["e1.0"],
        ),
        "procurement",
        {"content": f"需要{quantity_text}设计工具用于测试用途"},
        {"e1.0": {"kind": "item", "data": {"item_id": "design-seat"}}},
    )
    assert result["quantity"] == expected


def test_quantity_unit_xiang_still_rejected():
    with pytest.raises(ApprovalError) as exc:
        project_goal(
            SimpleNamespace(
                quantity_text="一箱",
                purpose_text="测试用途",
                people=[],
                items=["e1.0"],
            ),
            "procurement",
            {"content": "需要一箱设计工具用于测试用途"},
            {"e1.0": {"kind": "item", "data": {"item_id": "design-seat"}}},
        )
    assert exc.value.detail == "assistant_goal_quantity_unproven"
