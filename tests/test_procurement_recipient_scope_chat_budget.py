"""Handbook budget wording through public procurement conversation routes."""

import json
from uuid import uuid4

import pytest

from tests.test_batch1_procurement_rules_integration import prepare, turn
from tests.test_d2_assistant_integration import BASE, ok, post
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement, quote

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def test_handbook_spoken_cap_reaches_quote_and_blocks_proposal(procurement):
    c = procurement
    api, who = c["client"], "emp"
    headers = auth(who)
    before = c["store"].snapshot(c["tenant"])
    text = "给我买一席 ci-seat 做接口构建，最多 50 元"
    intake = {"content": text}
    entry = ok(await api.post("/v1/assistant/procurement-intake", headers=headers, json=intake))
    assert entry["status"] == "ready"
    sid = ok(await post(c, "", {"business_type": "procurement", "procurement_intake": intake}))[
        "id"
    ]
    first = ok(await turn(c, sid, 0, text))
    path = f"{BASE}/{sid}"
    workspace = path + "/procurement-workspace"
    initial = ok(await api.get(workspace, headers=headers))["draft"]
    assert initial["lines"][0]["quantity"] == 1

    # Complete the other fields without repeating or rewriting the spoken cap.
    filled = ok(await turn(c, sid, first["version"], "用途：接口构建。使用人是：emp。"))
    demand = ok(await api.get(workspace, headers=headers))["draft"]
    assert demand["lines"] == [{"item_id": "ci-seat", "quantity": 1, "assignee_ids": [who]}]
    assert demand["purpose"] == "接口构建"
    saved = ok(
        await turn(
            c,
            sid,
            filled["version"],
            "保存采购草稿",
            facts={
                "procurement_draft": json.dumps(
                    {"lines": demand["lines"], "purpose": demand["purpose"]}, ensure_ascii=False
                )
            },
        )
    )
    preview = await prepare(c, sid, saved["version"], who)
    supplier_quote = ok(await quote(c, "ci-seat", 1, who))
    assert supplier_quote["total_cents"] == preview["total_cents"] == 5500
    proposed = await post(
        c,
        f"/{sid}/proposals",
        {
            "proposal_key": str(uuid4()),
            "expected_version": saved["version"],
            "request": {
                "business_type": "procurement",
                "text": "接口构建",
                "purpose": demand["purpose"],
                "department_id": "front",
                "lines": [{**demand["lines"][0], "quote": supplier_quote["quote"]}],
                "expected_total_cents": supplier_quote["total_cents"],
            },
        },
    )
    assert not ok(await api.get("/v1/procurement/requests", headers=headers))["items"]
    assert c["store"].snapshot(c["tenant"]) == before
    assert (
        entry["requirement"].get("budget_cents"),
        first["requirement_state"].get("budget_cents"),
        initial["budget_cents"],
        demand["budget_cents"],
        preview["status"],
        preview.get("excess_cents"),
        proposed.status_code,
    ) == (5000, 5000, 5000, 5000, "over_budget", 500, 409)
    assert proposed.json()["detail"] == "assistant_procurement_over_budget"
    assert "request" not in preview
    view = ok(await api.get(path, headers=headers))
    assert view["turns"][0]["content"] == text
    assert not view["proposals"] and not view["submissions"]
    assert ok(await api.get(workspace, headers=headers))["draft"] == demand

    updated = ok(await turn(c, sid, saved["version"], "预算从 50 元改为 55 元。"))
    revised = ok(await api.get(workspace, headers=headers))["draft"]
    assert revised == {**demand, "budget_cents": 5500}
    exact = await prepare(c, sid, updated["version"], who)
    assert (exact["status"], exact["total_cents"], exact["budget_cents"]) == ("ready", 5500, 5500)
    assert not ok(await api.get(path, headers=headers))["submissions"]
    assert c["store"].snapshot(c["tenant"]) == before


@pytest.mark.parametrize(
    "text,quantity",
    [
        ("帮我买 ci-seat，最多2席，用于接口构建。", 2),
        ("帮我买一席 ci-seat，原价 55 元，用于接口构建。", 1),
        ("帮我买一席 ci-seat，原价最多 55 元，用于接口构建。", 1),
    ],
)
async def test_non_budget_amounts_do_not_create_a_spending_cap(procurement, text, quantity):
    c = procurement
    api, headers = c["client"], auth("emp")
    intake = {"content": text}
    entry = ok(await api.post("/v1/assistant/procurement-intake", headers=headers, json=intake))
    assert entry["status"] == "ready"
    sid = ok(await post(c, "", {"business_type": "procurement", "procurement_intake": intake}))[
        "id"
    ]
    saved = ok(await turn(c, sid, 0, text))["requirement_state"]
    draft = ok(await api.get(f"{BASE}/{sid}/procurement-workspace", headers=headers))["draft"]
    assert draft["lines"][0]["quantity"] == quantity
    assert draft["budget_cents"] is None
    for state in (entry["requirement"], saved):
        assert state.get("budget_cents") is None and not state.get("budget_pending")
