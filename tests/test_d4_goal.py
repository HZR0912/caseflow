from types import SimpleNamespace

import pytest
from core.assistant.procurement_goal import named_recipients, project_goal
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


@pytest.mark.parametrize(
    "text,expected",
    [
        ("我要办理两席持续集成席位，使用人是hr和emp", ["hr", "emp"]),
        ("使用人是：hr和emp", ["hr", "emp"]),
        ("使用人：hr、emp", ["hr", "emp"]),
        ("使用人是hr, emp", ["hr", "emp"]),
        ("给hr和emp办理两席", ["hr", "emp"]),
        ("hr和emp已确定", ["hr", "emp"]),
        ("不要给hr, 给emp", ["emp"]),
        ("使用人是back_emp和emp-back", []),
        ("为hr部门买两席", []),
        ("为公司项目推进买两席，找hr问一下", []),
        ("使用人是other", []),
        ("使用人是张三和李四", ["u1", "u2"]),
        ("使用人是张伟", []),
    ],
)
def test_named_recipients_extracts_person_ids_and_unique_names(text, expected):
    directory = {
        "department_id": "front",
        "items": [
            {"id": "emp", "department_id": "front"},
            {"id": "hr", "department_id": "front"},
            {"id": "lead", "department_id": "front"},
            {"id": "u1", "department_id": "front", "display_name": "张三"},
            {"id": "u2", "department_id": "front", "display_name": "李四"},
            {"id": "u3", "department_id": "front", "display_name": "张伟"},
            {"id": "u4", "department_id": "front", "display_name": "张伟"},
            {"id": "other", "department_id": "back", "display_name": "王五"},
        ],
    }
    assert named_recipients(text, directory) == expected
