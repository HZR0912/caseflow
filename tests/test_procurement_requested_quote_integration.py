"""A saved message is not permission to submit, and a catalog estimate isn't a quote."""

import pytest

from tests.test_batch1_procurement_rules_integration import conversation, turn
from tests.test_d2_assistant_integration import BASE, ok, post
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def test_employee_requests_current_draft_quote_without_submitting(procurement):
    c, who = procurement, "hr"
    sid = await conversation(c, who)
    first = ok(await turn(c, sid, 0, "帮我买 2 席 ci-seat，分别给 hr 和 emp，用于构建。", who))
    before = c["store"].snapshot(c["tenant"])
    read = ok(await turn(c, sid, 1, "先不要取正式报价，这两席按目录多少钱？", who))
    assert "估算" in read["procurement_reply"] and "110" in read["procurement_reply"]
    request = ok(await turn(c, sid, 2, "请为当前草稿取得正式报价，先别提交。", who))
    assert request["requirement_state"] == first["requirement_state"]
    assert not request.get("procurement_reply"), "A catalog answer suppressed the quote request"
    body = {"turn_key": request["turn_key"], "expected_version": request["version"]}
    output = ok(await post(c, f"/{sid}/runs", body, who))
    assert output["status"] == "completed", output["result"]
    assert output["usage"]["model_calls"] == 0 and output["usage"]["tool_calls"] == 2
    catalog, quote = output["result"]["observations"]
    assert catalog["tool"] == "catalog" and quote["effect"] == "auxiliary_quote_write"
    issued = quote["items"][0]["data"]
    assert (issued["item_id"], issued["quantity"], issued["total_cents"]) == ("ci-seat", 2, 11000)
    assert issued["expires_at"] and "quote" not in issued
    answer = output["result"]["explanation"]["headline"]
    assert all(s in answer for s in ("正式报价", "ci-seat", "2 席", "110.00", "未提交"))
    replay = ok(await post(c, f"/{sid}/runs", body, who))
    assert replay["result"]["explanation"] == output["result"]["explanation"]
    assert replay["usage"] == output["usage"]
    view = ok(await c["client"].get(f"{BASE}/{sid}", headers=auth(who)))
    assert view["requirement_state"] == first["requirement_state"]
    assert not view["proposals"] and not view["submissions"]
    assert c["store"].snapshot(c["tenant"]) == before


@pytest.mark.parametrize(
    ("demand", "expected"),
    [
        # Keep the original node IDs for comparison against CI #14.
        pytest.param(
            "帮我买 2 席 ci-seat，用于构建。",
            ("ci-seat：本行还需指定 2 位使用人", "未取正式报价", "申请未提交"),
            id="帮我买 2 席 ci-seat，用于构建。-名单",
        ),
        pytest.param(
            "优先复用，帮我采购 2 席 ci-seat，给 hr 和 emp，用于构建。",
            ("补买", "未取正式报价"),
            id="优先复用，帮我采购 2 席 ci-seat，给 hr 和 emp，用于构建。-补买",
        ),
    ],
)
async def test_quote_request_cannot_supply_missing_authority(procurement, demand, expected):
    c, who = procurement, "hr"
    sid = await conversation(c, who)
    ok(await turn(c, sid, 0, demand, who))
    saved = ok(await turn(c, sid, 1, "帮我拿一份供应商报价。", who))
    out = ok(
        await post(c, f"/{sid}/runs", {"turn_key": saved["turn_key"], "expected_version": 2}, who)
    )
    answer = out["result"]["explanation"]["headline"]
    assert all(fragment in answer for fragment in expected), answer
    assert out["usage"]["tool_calls"] == 0 and not out["result"]["observations"]


async def test_employee_checks_catalog_then_requests_supplier_price_and_expiry(procurement):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    c, who = procurement, "emp"
    sid = await conversation(c, who)
    first = ok(await turn(c, sid, 0, "申请采购 1 席 ci-seat，给 emp，用于夜间构建。", who))
    text = (
        "现在草稿上写的是我一席，没错。55 块只是目录价吧？"
        "帮我拿一下供应商这会儿的正式报价，看看实际多少、能留到什么时候，先别提交。"
    )
    saved = ok(await turn(c, sid, 1, text, who))
    assert saved["requirement_state"] == first["requirement_state"]
    out = ok(
        await post(c, f"/{sid}/runs", {"turn_key": saved["turn_key"], "expected_version": 2}, who)
    )
    assert out["status"] == "completed"
    quote = out["result"]["observations"][-1]["items"][0]["data"]
    expiry = datetime.fromtimestamp(quote["expires_at"], ZoneInfo("Asia/Shanghai")).strftime(
        "%Y-%m-%d %H:%M"
    )
    text = out["result"]["explanation"]["headline"]
    assert "55.00" in text and "未提交" in text and expiry in text
