"""Employee wording through the real procurement conversation API."""

import pytest

from tests.test_batch1_procurement_rules_integration import conversation, intake, turn
from tests.test_d2_assistant_integration import BASE, ok
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def test_employee_keeps_self_draft_without_sending_for_approval(procurement):
    c = procurement
    text = (
        "55 块的持续集成席位就行，先给我自己留一席的采购草稿吧，"
        "用来跑组里的构建流水线。先别送审批。"
    )
    before = c["store"].snapshot(c["tenant"])
    assert (await intake(c, text))["intent"] == "start"
    sid = await conversation(c)
    saved = ok(await turn(c, sid, 0, text))
    api, headers = c["client"], auth("emp")
    path = f"{BASE}/{sid}"
    view = ok(await api.get(path, headers=headers))
    workspace = ok(await api.get(path + "/procurement-workspace", headers=headers))

    assert view["requirement_state"] == saved["requirement_state"]
    assert view["requirement_state"]["intent"] == "start"
    assert view["turns"][-1]["content"] == text
    assert workspace["draft"] == {
        "lines": [{"item_id": "ci-seat", "quantity": 1, "assignee_ids": ["emp"]}],
        "purpose": "跑组里的构建流水线",
        "budget_cents": None,
        "assignment_intent": "assign_now",
    }, saved.get("procurement_reply")
    assert "尚未提交" in saved["procurement_reply"]
    assert workspace["request_ref"] is None
    assert not view["proposals"] and not view["submissions"]
    assert not ok(await api.get("/v1/approval-requests", headers=headers))["items"]
    assert c["store"].snapshot(c["tenant"]) == before


async def test_employee_pause_acknowledged_on_active_and_paused_draft(procurement):
    c = procurement
    api, headers = c["client"], auth("emp")
    sid = await conversation(c)
    path = f"{BASE}/{sid}"
    before = c["store"].snapshot(c["tenant"])
    ready = ok(await turn(c, sid, 0, "帮我采购 1 席 ci-seat，用于研发构建。使用人是：emp。"))
    active = ok(await api.get(path + "/procurement-workspace", headers=headers))
    assert active["draft"]["lines"][0]["assignee_ids"] == ["emp"]
    text = "我刚问了同事，组里的构建机还能顶一阵，这席我暂时用不上了。先搁着吧，不用继续办。"
    for _ in range(2):
        ready = ok(await turn(c, sid, ready["version"], text))
        assert ready["requirement_state"]["intent"] == "withdrawn"
        assert ready.get("procurement_reply") == "采购办理已暂停。"

    view = ok(await api.get(path, headers=headers))
    workspace = ok(await api.get(path + "/procurement-workspace", headers=headers))
    assert view["turns"][-1]["procurement_reply"] == "采购办理已暂停。"
    assert view["requirement_state"]["lines"][0]["assignee_ids"] == ["emp"]
    assert view["requirement_state"]["purpose"] == "研发构建"
    assert workspace["draft"] is None and workspace["request_ref"] is None
    assert not view["proposals"] and not view["submissions"]
    assert c["store"].snapshot(c["tenant"]) == before
