"""Replay the two-product draft request in an existing procurement conversation."""

from uuid import uuid4

import pytest

from tests.test_batch1_procurement_rules_integration import conversation, turn
from tests.test_d2_assistant_integration import BASE, ok, post
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def test_spoken_two_product_draft_after_consulting(procurement):
    c, who = procurement, "peer"
    api, headers = c["client"], auth(who)
    sid = await conversation(c, who)
    path = f"{BASE}/{sid}"
    before = c["store"].snapshot(c["tenant"])

    # A consultation in an existing conversation does not populate its draft.
    read = ok(await turn(c, sid, 0, "持续集成只看一席，是多少钱？", who))
    assert "55.00" in read["procurement_reply"]
    assert not read["requirement_state"].get("intent")
    assert not read["requirement_state"].get("lines")
    question = ok(
        await turn(c, sid, read["version"], "请准备一份采购草稿：持续集成一席是多少钱？", who)
    )
    assert question["requirement_state"] == read["requirement_state"]

    body = {
        "turn_key": str(uuid4()),
        "expected_version": question["version"],
        "content": (
            "请准备一份采购草稿：一席代码托管和一席持续集成，给我同部门的一位同事，"
            "用于维护项目代码和自动构建。两项合计不能超过 1400 元，我先核对。"
        ),
    }
    saved = ok(await post(c, f"/{sid}/turns", body, who))
    state = saved["requirement_state"]
    assert state.get("intent") == "start", saved["procurement_reply"]
    assert [(line["item_id"], line["quantity"]) for line in state["lines"]] == [
        ("code-seat", 1),
        ("ci-seat", 1),
    ]
    assert all(not line.get("assignee_ids") for line in state["lines"])
    assert state["purpose"] == "维护项目代码和自动构建"
    assert state["budget_cents"] == 140000 and not state.get("budget_pending")
    assert not state.get("deferred_assignment")

    replay = ok(await post(c, f"/{sid}/turns", body, who))
    view = ok(await api.get(path, headers=headers))
    assert replay["replayed"] and view["version"] == saved["version"]
    assert view["requirement_state"] == state
    assert view["turns"][-1]["content"] == body["content"]
    assert not view["proposals"] and not view["submissions"]

    workspace_path = path + "/procurement-workspace"
    workspace = ok(await api.get(workspace_path, headers=headers))
    draft = workspace["draft"]
    assert draft["budget_cents"] == 140000 and draft["assignment_intent"] == "assign_now"
    assert draft["purpose"] == state["purpose"]
    assert [
        (line["item_id"], line["quantity"], line["assignee_ids"]) for line in draft["lines"]
    ] == [
        ("code-seat", 1, []),
        ("ci-seat", 1, []),
    ]
    for edited, detail in (
        ({**draft, "budget_cents": 140001}, "assistant_procurement_workspace_constraints_changed"),
        (draft, "assistant_procurement_single_unassigned_unsupported"),
    ):
        quote = await api.post(
            workspace_path + "/quote",
            json={"expected_version": workspace["version"], "draft": edited},
            headers=headers,
        )
        assert quote.status_code == 409 and quote.json()["detail"] == detail
    # The hard ceiling is checked even before validating the quote proof or assigning seats.
    over = await api.post(
        workspace_path + "/submit",
        json={
            "expected_version": workspace["version"],
            "draft": draft,
            "expected_total_cents": 140001,
            "quotes": [None, None],
            "allocation_digest": "0" * 64,
        },
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert over.status_code == 409 and over.json()["detail"] == "assistant_procurement_over_budget"
    assert c["store"].snapshot(c["tenant"]) == before
