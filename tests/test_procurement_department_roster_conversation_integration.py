"""Acceptance B through chat, workspace, and the existing confirmation endpoint."""

import json
from hashlib import sha256
from secrets import token_urlsafe
from uuid import uuid4

import pytest
from scripts.procurement_company_directory import prepare_company_directory

from tests.test_batch1_procurement_rules_integration import conversation, prepare, turn
from tests.test_d2_assistant_integration import BASE, ok, post
from tests.test_d4_procurement_integration import commit
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


@pytest.fixture
async def department_manager(procurement):
    c = procurement
    token = token_urlsafe(24)
    settings = c["holder"][0]
    credentials = await prepare_company_directory(c)
    c["holder"][0] = settings.model_copy(
        update={
            "auth_credentials": [
                item.model_copy(update={"token_sha256": sha256(token.encode()).hexdigest()})
                if item.user_id == "manager_01"
                else item
                for item in credentials
            ]
        }
    )
    return c, token


@pytest.mark.parametrize(
    "content",
    [
        "给本部门的两位员工办理 `design-seat` 两席，用途“设计联调”",
        "新建 design-seat 两席，分别给本部门两名员工，用途“设计联调”",
    ],
)
async def test_manager_reviews_quote_before_submitting(department_manager, content):
    c, who = department_manager
    api, headers = c["client"], auth(who)
    before = c["store"].snapshot(c["tenant"])
    intake = {"content": content}
    entry = ok(await api.post("/v1/assistant/procurement-intake", headers=headers, json=intake))
    assert entry["status"] == "ready", entry.get("ask")
    created = ok(
        await post(c, "", {"business_type": "procurement", "procurement_intake": intake}, who)
    )
    sid = created["id"]
    path = f"{BASE}/{sid}"
    saved = ok(await turn(c, sid, 0, content, who, facts={"procurement_item_id": "design-seat"}))
    reply = saved.get("procurement_reply") or ""
    workspace = ok(await api.get(path + "/procurement-workspace", headers=headers))
    draft = workspace["draft"]
    assert (draft["lines"], draft["purpose"]) == (
        [
            {
                "item_id": "design-seat",
                "quantity": 2,
                "assignee_ids": ["employee_01", "employee_02"],
            }
        ],
        "设计联调",
    ), reply
    assert all(word in reply for word in ("林澈", "周宁", "设计联调", "尚未提交")), reply
    view = ok(await api.get(path, headers=headers))
    assert view["turns"][-1]["procurement_reply"] == reply
    assert not view["submissions"] and not view["proposals"] and workspace["request_ref"] is None
    assert c["store"].snapshot(c["tenant"]) == before
    reviewed = ok(
        await turn(
            c,
            sid,
            workspace["version"],
            "保存采购草稿",
            who,
            {
                "procurement_draft": json.dumps(
                    {"lines": draft["lines"], "purpose": draft["purpose"]}
                )
            },
        )
    )
    price = await prepare(c, sid, reviewed["version"], who)
    assert price["status"] == "ready" and price["total_cents"] == 519800
    proposal = ok(
        await post(
            c,
            f"/{sid}/proposals",
            {
                "proposal_key": str(uuid4()),
                "expected_version": reviewed["version"],
                "request": price["request"],
            },
            who,
        )
    )
    assert not ok(await api.get(path, headers=headers))["submissions"]
    submitted = await commit(c, sid, proposal, who)
    request = ok(await api.get("/v1/approval-requests/" + submitted["id"], headers=headers))
    assert request["current_gate"] == "procurement" and request["candidate_ids"] == [
        "senior_manager_01"
    ]
    assert [gate["gate_id"] for gate in request["gates"]] == ["procurement", "finance"]
    assert len(ok(await api.get(path, headers=headers))["submissions"]) == 1


async def test_department_roster_answers_pending_recipient_question(department_manager):
    c, who = department_manager
    sid = await conversation(c, who)
    first = ok(await turn(c, sid, 0, "帮我买两席 design-seat，用于设计联调", who))
    assert "给谁" in first["procurement_reply"]
    saved = ok(await turn(c, sid, first["version"], "本部门的两位员工", who))
    reply = saved.get("procurement_reply") or ""
    workspace = ok(await c["client"].get(f"{BASE}/{sid}/procurement-workspace", headers=auth(who)))
    assert workspace["draft"]["lines"][0]["assignee_ids"] == ["employee_01", "employee_02"], reply
    assert workspace["draft"]["purpose"] == "设计联调" and workspace["request_ref"] is None
    assert all(word in reply for word in ("林澈", "周宁", "尚未提交")), reply
    repeated = ok(await turn(c, sid, saved["version"], "本部门的两位员工", who))
    assert repeated["requirement_state"] == saved["requirement_state"]
    assert all(word in repeated["procurement_reply"] for word in ("林澈", "周宁", "尚未提交"))


async def test_ambiguous_group_does_not_quote_old_names(department_manager):
    c, who = department_manager
    sid = await conversation(c, who)
    original = ok(await turn(c, sid, 0, "帮我买一席 design-seat，给林澈，用于草图", who))
    updated = ok(
        await turn(c, sid, original["version"], "名单改为本部门一名员工，用途“设计联调”", who)
    )
    reply = updated.get("procurement_reply") or ""
    assert all(x in reply for x in ("林澈", "周宁", "哪一位")), reply
    assert "许岚" not in reply and "陈衡" not in reply
    assert updated["requirement_state"]["purpose"] == "设计联调"
    quote = ok(await turn(c, sid, updated["version"], "请为当前草稿取得正式报价", who))
    assert "未取正式报价" in (quote.get("procurement_reply") or "")
    prepare_response = await post(
        c, f"/{sid}/procurement-prepare", {"expected_version": quote["version"]}, who
    )
    assert prepare_response.status_code == 409
    chosen = ok(await turn(c, sid, quote["version"], "名单改为周宁", who))
    assert chosen["requirement_state"]["assignee_ids"] == ["employee_02"]
    view = ok(await c["client"].get(f"{BASE}/{sid}", headers=auth(who)))
    assert not view["proposals"] and not view["submissions"]
