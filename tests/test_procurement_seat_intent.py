import pytest
from core.assistant.procurement_goal import requirement_update


@pytest.mark.parametrize("verb", ["准备", "申请", "保存"])
def test_request_for_catalog_seats_keeps_quantity_and_cap(verb):
    state = requirement_update(f"麻烦{verb}两席 ci-seat，用于发布演练，预算上限 86 元")
    assert state.get("intent") == "start"
    assert state["quantity"] == 2
    assert state["budget_cents"] == 8600
    assert state["purpose"] == "发布演练"


@pytest.mark.parametrize(
    "text",
    [
        "不要准备两席 ci-seat，只核算费用",
        "准备两席 ci-seat 需要多少钱？",
        "入职材料里要保存两席 ci-seat 的说明",
        "保存两席 ci-seat 的费用对比表",
    ],
)
def test_catalog_mention_in_other_tasks_does_not_authorize_procurement(text):
    assert not requirement_update(text).get("intent")
