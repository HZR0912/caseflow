import pytest
from core.assistant.contracts import Turn
from core.assistant.routing import choice_clauses, person_literal


@pytest.mark.parametrize(
    "text, term, expected",
    [
        ("张三离职", "张三", True),
        ("给李四办入职", "李四", True),
        ("王李四离职", "李四", False),
        ("李四元离职", "李四", False),
        ("为 Trusted peer 办理离职", "Trusted peer", True),
        ("为 Trusted peer2 办理离职", "Trusted peer", False),
    ],
)
def test_choice_person_requires_a_complete_literal(text, term, expected):
    assert person_literal(text, term) is expected


def test_canonical_turn_payload_without_choice_keeps_old_replay_hash_input():
    original = {
        "turn_key": "32d27993-0de0-4a5e-811b-eb40bc6017bc",
        "content": "我的入职事项",
        "facts": {},
        "expected_version": 0,
    }
    assert Turn.model_validate(original).model_dump(mode="json") == original


def test_plan_example_can_select_either_independent_clause():
    assert choice_clauses("张三离职，同时给李四办入职", {"offboarding", "onboarding"}) == {
        "offboarding": "张三离职",
        "onboarding": "给李四办入职",
    }
