"""First-submission procurement contracts against the ordinary assistant APIs."""

import json
from uuid import uuid4

import pytest

from tests.test_d2_assistant_integration import BASE, ok, post
from tests.test_d4_procurement_integration import commit, send
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_completion_integration import post as procurement_post
from tests.test_p7_completion_integration import purchased_unassigned
from tests.test_p7_procurement_integration import decide, drive, procurement, quote

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def intake(c, content, context=None):
    return ok(
        await c["client"].post(
            "/v1/assistant/procurement-intake",
            headers=auth("emp"),
            json={"content": content, "context": context or []},
        )
    )


async def test_explicit_start_clarification_and_empty_condition_are_read_only(procurement):
    c = procurement
    before = c["store"].snapshot(c["tenant"])
    ready = await intake(c, "那就给我办一席", ["持续集成席位多少钱？"])
    assert (ready["intent"], ready["status"]) == ("start", "ready")
    assert ready["requirement"]["quantity"] == 1
    assert ready["requirement"]["item_id"] == "ci-seat"
    assert (await intake(c, "好"))["intent"] == "none"
    ambiguous = await intake(c, "帮我采购两三个 ci-seat")
    assert ambiguous["status"] == "clarify" and ambiguous["ask"]["type"] == "quantity"
    conditional = await intake(c, "ci-seat 有空席就给我办，没有就算了")
    assert (conditional["intent"], conditional["status"]) == ("conditional", "condition_not_met")
    assert not ok(await c["client"].get(BASE, headers=auth("emp")))["items"]
    assert c["store"].snapshot(c["tenant"]) == before


async def conversation(c, who="emp"):
    return ok(await post(c, "", {"business_type": "procurement"}, who))["id"]


async def test_intake_carries_quantity_and_purpose_until_item_is_named(procurement):
    c = procurement
    before = c["store"].snapshot(c["tenant"])
    result = await intake(c, "ci-seat", ["请采购两席", "用于发布评审"])
    assert result["status"] == "ready"
    state = result["requirement"]
    assert (state["quantity"], state["purpose"], state["item_id"]) == (2, "发布评审", "ci-seat")
    assert c["store"].snapshot(c["tenant"]) == before


async def test_intake_retains_cost_limit_without_fetching_quote(procurement):
    c = procurement
    before = c["store"].snapshot(c["tenant"])
    result = await intake(c, "麻烦准备两席 ci-seat，费用预算上限 86 元")
    assert result["status"] == "ready"
    requirement = result["requirement"]
    assert (requirement["item_id"], requirement["quantity"], requirement["budget_cents"]) == (
        "ci-seat",
        2,
        8600,
    )
    assert not ok(await c["client"].get(BASE, headers=auth("emp")))["items"]
    assert c["store"].snapshot(c["tenant"]) == before


async def turn(c, sid, version, content, who="emp", facts=None):
    return await post(
        c,
        f"/{sid}/turns",
        {
            "turn_key": str(uuid4()),
            "expected_version": version,
            "content": content,
            "facts": facts or {},
        },
        who,
    )


@pytest.mark.parametrize("attempt_quote", [False, True], ids=["draft", "server-guard"])
async def test_named_assignees_reach_structured_draft(procurement, monkeypatch, attempt_quote):
    from core.assistant.queries import ReadTools
    from core.errors import ApprovalError
    from jsonschema import Draft202012Validator

    from tests.test_d3_assistant_integration import ScriptedModel, install
    from tests.test_d9_fact_schema import model_schema

    c = procurement
    who = "lead"
    sid = await conversation(c, who)
    first = "帮我采购 2 席 ci-seat，用于研发构建"
    second = "使用人是：hr和emp"
    ok(await turn(c, sid, 0, first, who))
    key = str(uuid4())
    saved = ok(
        await post(
            c,
            f"/{sid}/turns",
            {"turn_key": key, "expected_version": 1, "content": second},
            who,
        )
    )
    assert saved["requirement_state"]["intent"] == "start"
    before = c["store"].snapshot(c["tenant"])
    quote_errors = []
    call = ReadTools.call

    async def capture_quote_error(tools, query, observations):
        try:
            return await call(tools, query, observations)
        except ApprovalError as exc:
            if query.tool == "quote":
                quote_errors.append(exc.status)
            raise

    monkeypatch.setattr(ReadTools, "call", capture_quote_error)

    def script(context):
        assert context["procurement_quote_enabled"] is False
        assert context["user"]["content"] == second and context["history"] == [first]
        observations = context["observations"]
        decision = {"intent": "procurement"}
        if not observations:
            decision["queries"] = [
                {"tool": "catalog", "query": "ci-seat"},
                {"tool": "people", "query": "hr"},
                {"tool": "people", "query": "emp"},
            ]
        else:
            catalog, hr, emp = observations[:3]
            item = catalog["items"][0]["ref"]
            people = [hr["items"][0]["ref"], emp["items"][0]["ref"]]
            if len(observations) == 3:
                if attempt_quote:
                    return {**decision, "queries": [{"tool": "quote", "ref": item, "quantity": 2}]}
                decision["queries"] = [{"tool": "licenses", "ref": item}]
            else:
                licenses = observations[3]
                assert licenses["complete"] and not licenses["items"]
                decision["candidate"] = {
                    "action": "request_quote",
                    "evidence": [item, *people, licenses["ref"]],
                    "lines": [{"item": item, "people": people, "licenses": [], "quantity": 2}],
                }
                decision["procurement_goal"] = {
                    "items": [item],
                    "people": people,
                    "quantity_text": "2 席",
                    "purpose_text": "研发构建",
                }
        Draft202012Validator(model_schema(context)).validate(decision)
        return decision

    install(c, ScriptedModel(script))
    result = ok(
        await post(c, f"/{sid}/runs", {"turn_key": key, "expected_version": saved["version"]}, who)
    )
    if attempt_quote:
        assert quote_errors == [409]
        assert result["status"] == "waiting"
        assert result["result"]["reason"] == "assistant_procurement_quote_requires_structured_draft"
        assert result["result"]["explanation"]["kind"] == "procurement_quote_requires_draft"
    else:
        assert result["status"] == "completed", result
        assert result["usage"]["tool_calls"] == 4
        decision = result["result"]["decision"]
        assert decision["candidate"]["action"] == "request_quote"
        draft = decision["procurement_draft"]
        assert draft["item_ids"] == ["ci-seat"] and draft["quantity"] == 2
        assert sorted(draft["assignee_ids"]) == ["emp", "hr"]
    assert c["store"].snapshot(c["tenant"]) == before


async def test_ambiguous_update_disables_old_draft_until_explicit_quantity(procurement):
    c = procurement
    sid = await conversation(c)
    ok(await turn(c, sid, 0, "给我办一席 ci-seat，用于测试"))
    changed = ok(await turn(c, sid, 1, "改成两三个"))
    state = changed.get("requirement_state") or {}
    assert state.get("quantity_pending") is True and state["quantity"] is None
    rejected = await post(
        c,
        f"/{sid}/proposals",
        {
            "proposal_key": str(uuid4()),
            "expected_version": changed["version"],
            "request": {
                "text": "采购",
                "purpose": "测试",
                "expected_total_cents": 0,
                "lines": [{"item_id": "ci-seat", "quantity": 1, "assignee_ids": ["emp"]}],
            },
        },
    )
    assert rejected.status_code == 409
    assert rejected.json()["detail"] == "assistant_procurement_quantity_unresolved"
    selected = ok(await turn(c, sid, 2, "2 席"))
    assert selected["requirement_state"]["quantity"] == 2
    view = ok(await c["client"].get(f"{BASE}/{sid}", headers=auth("emp")))
    assert view["requirement_state"]["quantity"] == 2


async def save(c, sid, version, quantity, assignees, who="hr", exception_reason="", reuse=True):
    return ok(
        await turn(
            c,
            sid,
            version,
            "保存采购草稿",
            who,
            {
                "procurement_draft": json.dumps(
                    {
                        "lines": [
                            {
                                "item_id": "ci-seat",
                                "quantity": quantity,
                                "assignee_ids": assignees,
                                "reuse": reuse,
                            }
                        ],
                        "purpose": "研发用",
                        "exception_reason": exception_reason,
                    }
                )
            },
        )
    )


async def prepare(c, sid, version, who="hr"):
    return ok(await post(c, f"/{sid}/procurement-prepare", {"expected_version": version}, who))


async def test_reuse_shortfall_never_quotes_without_authorization(procurement):
    c = procurement
    await purchased_unassigned(c)
    sid = await conversation(c, "hr")
    ok(await turn(c, sid, 0, "办三席 ci-seat，优先复用", "hr"))
    saved = await save(c, sid, 1, 3, ["emp", "peer", "lead"], exception_reason="研发需要")
    before = c["store"].snapshot(c["tenant"])
    blocked = await prepare(c, sid, saved["version"])
    assert blocked["status"] == "topup_required"
    assert blocked["lines"] == [{"item_id": "ci-seat", "quantity": 3, "reuse": 2, "purchase": 1}]
    assert c["store"].snapshot(c["tenant"]) == before
    assert "request" not in blocked and "total_cents" not in blocked
    denied = ok(await turn(c, sid, saved["version"], "不用补买 1 席", "hr"))
    assert (await prepare(c, sid, denied["version"]))["status"] == "topup_required"
    assert c["store"].snapshot(c["tenant"]) == before


@pytest.mark.parametrize(
    "text", ["别给我办一席 ci-seat", "不用帮我买两席 ci-seat", "请先别采购 1 席 ci-seat"]
)
async def test_negative_instruction_never_starts_procurement(procurement, text):
    assert (await intake(procurement, text))["intent"] == "none"


async def test_explicit_self_is_one_recipient_without_authorizing_buy_then_assign(procurement):
    c = procurement
    sid = await conversation(c, "hr")
    result = ok(
        await turn(
            c,
            sid,
            0,
            "给我办 3 席 ci-seat 用于研发，其中一席给我，其余人员待定",
            "hr",
            {
                "procurement_item_id": "ci-seat",
            },
        )
    )
    state = result["requirement_state"]
    assert state["quantity"] == 3 and state["assignee_ids"] == ["hr"]
    assert not state.get("deferred_assignment")
    workspace = ok(await c["client"].get(f"{BASE}/{sid}/procurement-workspace", headers=auth("hr")))
    assert workspace["draft"]["assignment_intent"] == "assign_now"
    assert workspace["draft"]["lines"][0]["assignee_ids"] == ["hr"]


async def test_named_person_ids_fill_requirement_state_and_workspace_before_purpose(procurement):
    c = procurement
    sid = await conversation(c, "lead")
    saved = ok(
        await turn(
            c,
            sid,
            0,
            "我要办理两席持续集成席位，使用人是hr和emp",
            "lead",
            {"procurement_item_id": "ci-seat"},
        )
    )
    assert saved["requirement_state"]["assignee_ids"] == ["hr", "emp"]
    workspace = ok(
        await c["client"].get(f"{BASE}/{sid}/procurement-workspace", headers=auth("lead"))
    )
    assert workspace["draft"]["lines"][0]["assignee_ids"] == ["hr", "emp"]

    sid2 = await conversation(c, "lead")
    t1 = ok(
        await turn(
            c,
            sid2,
            0,
            "我要办理两席持续集成席位",
            "lead",
            {"procurement_item_id": "ci-seat"},
        )
    )
    t2 = ok(
        await turn(
            c,
            sid2,
            t1["version"],
            "保存采购草稿",
            "lead",
            {
                "procurement_draft": json.dumps(
                    {
                        "lines": [{"item_id": "ci-seat", "quantity": 2, "assignee_ids": []}],
                        "purpose": "",
                    }
                )
            },
        )
    )
    t3 = ok(await turn(c, sid2, t2["version"], "使用人是：hr和emp", "lead"))
    assert t3["requirement_state"]["assignee_ids"] == ["hr", "emp"]
    assert t3["requirement_state"]["draft"]["lines"][0]["assignee_ids"] == ["hr", "emp"]
    workspace2 = ok(
        await c["client"].get(f"{BASE}/{sid2}/procurement-workspace", headers=auth("lead"))
    )
    assert workspace2["draft"]["lines"][0]["assignee_ids"] == ["hr", "emp"]


async def test_entry_keeps_exact_quantity_budget_and_recipient_intent(procurement):
    response = await intake(
        procurement, "请现在先买 3 席 ci-seat 用于研发构建，人员下周再定，本次预算最多 200 元。"
    )
    assert response["status"] == "ready"
    state = response["requirement"]
    assert (state["quantity"], state["budget_cents"], state["purpose"]) == (3, 20000, "研发构建")
    assert state["deferred_assignment"] is True
    response = await intake(procurement, "给我办 10 席 ci-seat 预算上限 500 元")
    assert response["status"] == "ready"
    state = response["requirement"]
    assert (state["quantity"], state["budget_cents"]) == (10, 50000)
    assert state.get("self_reference") is not True


async def test_condition_checked_again_on_conversation_creation_and_first_turn(procurement):
    c = procurement
    text = "ci-seat 有空席就给我办，没有就算了"
    result = await post(
        c, "", {"business_type": "procurement", "procurement_intake": {"content": text}}
    )
    assert result.status_code == 409
    assert result.json()["detail"] == "assistant_procurement_condition_not_met"
    assert not ok(await c["client"].get(BASE, headers=auth("emp")))["items"]
    sid = await conversation(c)
    rejected = await turn(c, sid, 0, text, facts={"procurement_item_id": "ci-seat"})
    assert rejected.status_code == 409
    assert rejected.json()["detail"] == "assistant_procurement_condition_not_met"


async def create_proposal(c, sid, version, request):
    return await post(
        c,
        f"/{sid}/proposals",
        {
            "proposal_key": str(uuid4()),
            "expected_version": version,
            "request": request,
        },
        "hr",
    )


async def test_budget_overage_and_exact_cap_use_supplier_total_and_preserve_draft(
    procurement, monkeypatch
):
    from unittest.mock import AsyncMock

    from core.procurement import supplier

    supplier_quote = AsyncMock(wraps=supplier.quote)
    monkeypatch.setattr(supplier, "quote", supplier_quote)
    c = procurement
    sid = await conversation(c, "hr")
    ok(await turn(c, sid, 0, "买 2 席 ci-seat，最多花 100 元", "hr"))
    draft = await save(c, sid, 1, 2, ["emp", "peer"], reuse=False)
    over = await prepare(c, sid, draft["version"])
    assert (over["status"], over["total_cents"], over["excess_cents"]) == (
        "over_budget",
        11000,
        1000,
    )
    view = ok(await c["client"].get(f"{BASE}/{sid}", headers=auth("hr")))
    assert view["requirement_state"]["draft"]["lines"][0]["quantity"] == 2
    assert not view["submissions"] and not view["proposals"]
    before = c["store"].snapshot(c["tenant"])
    reopened = ok(await c["client"].get(f"{BASE}/{sid}/procurement-options", headers=auth("hr")))
    assert reopened["stock_plan"] == {
        "status": "over_budget",
        "total_cents": 11000,
        "budget_cents": 10000,
        "excess_cents": 1000,
    }
    assert supplier_quote.await_count == 1
    assert c["store"].snapshot(c["tenant"]) == before
    updated = ok(await turn(c, sid, draft["version"], "预算改为 110 元", "hr"))
    changed = ok(await c["client"].get(f"{BASE}/{sid}/procurement-options", headers=auth("hr")))
    assert (changed["stock_plan"] or {}).get("status") != "over_budget"
    assert supplier_quote.await_count == 1
    ready = await prepare(c, sid, updated["version"])
    assert (ready["status"], ready["total_cents"], ready["budget_cents"]) == ("ready", 11000, 11000)
    proposal = ok(await create_proposal(c, sid, updated["version"], ready["request"]))
    order = await commit(c, sid, proposal, "hr")
    assert order["snapshot"]["procurement"]["total_cents"] == 11000
    assert not c["store"].snapshot(c["tenant"])["orders"]


async def test_partial_roster_persists_original_total_and_cannot_preview(procurement):
    c = procurement
    sid = await conversation(c, "hr")
    ok(await turn(c, sid, 0, "买 3 席 ci-seat", "hr"))
    saved = await save(c, sid, 1, 3, ["peer"], reuse=False)
    view = ok(await c["client"].get(f"{BASE}/{sid}", headers=auth("hr")))
    assert view["requirement_state"]["draft"]["lines"][0] == {
        "item_id": "ci-seat",
        "quantity": 3,
        "assignee_ids": ["peer"],
        "reuse": False,
    }
    assert (await prepare(c, sid, saved["version"]))["status"] == "assignees_pending"
    q = ok(await quote(c, "ci-seat", 3, "hr"))
    blocked = await create_proposal(
        c,
        sid,
        saved["version"],
        {
            "business_type": "procurement",
            "text": "采购",
            "purpose": "研发用",
            "department_id": "front",
            "lines": [
                {"item_id": "ci-seat", "quantity": 3, "assignee_ids": ["peer"], "quote": q["quote"]}
            ],
            "expected_total_cents": 16500,
        },
    )
    assert (
        blocked.status_code == 409
        and blocked.json()["detail"] == "assistant_procurement_assignees_pending"
    )
    direct_sid = await conversation(c, "hr")
    raw = await create_proposal(
        c,
        direct_sid,
        0,
        {
            "business_type": "procurement",
            "text": "采购",
            "purpose": "研发用",
            "department_id": "front",
            "lines": [
                {"item_id": "ci-seat", "quantity": 3, "assignee_ids": ["peer"], "quote": q["quote"]}
            ],
            "expected_total_cents": 16500,
        },
    )
    assert (
        raw.status_code == 409 and raw.json()["detail"] == "assistant_procurement_assignees_pending"
    )


async def test_live_stock_loss_requires_new_fixed_permission_but_fill_can_replan(procurement):
    c = procurement
    original, order_id = await purchased_unassigned(c)
    sid = await conversation(c, "hr")
    ok(await turn(c, sid, 0, "办 3 席 ci-seat，优先复用，只补买 1 席，预算 120 元", "hr"))
    saved = await save(c, sid, 1, 3, ["hr", "peer", "lead"], exception_reason="研发需要")
    first = await prepare(c, sid, saved["version"])
    assert first["status"] == "ready" and first["total_cents"] == 5500
    first_proposal = ok(await create_proposal(c, sid, saved["version"], first["request"]))
    confirmed = ok(
        await send(
            c,
            f"/{sid}/confirmations",
            {
                "confirmation_key": str(uuid4()),
                "expected_version": first_proposal["version"],
                "revision": first_proposal["revision"],
                "proposal_digest": first_proposal["proposal_digest"],
            },
            "hr",
        )
    )
    # A separate, approved revision consumes one real stock seat while this draft is open.
    used = ok(
        await procurement_post(
            c,
            f"/v1/procurement/requests/{original['id']}/revise",
            {
                "text": "交付原许可",
                "purpose": "分配给本人",
                "expected_total_cents": 0,
                "lines": [
                    {
                        "item_id": "ci-seat",
                        "quantity": 1,
                        "reuse_order_id": order_id,
                        "assignee_ids": ["emp"],
                    }
                ],
            },
        )
    )
    assert (
        await decide(c, used["id"], used["plan_hash"], "procurement", "lead")
    ).status_code == 200
    assert await drive(c, used["id"]) == "succeeded"
    blocked = await prepare(c, sid, first_proposal["version"])
    assert blocked["status"] == "topup_required" and blocked["lines"][0]["purchase"] == 2
    assert "total_cents" not in blocked
    stale = await send(
        c, f"/{sid}/submissions", {"confirmation_id": confirmed["confirmation_id"]}, "hr"
    )
    assert (
        stale.status_code == 409
        and stale.json()["detail"] == "assistant_procurement_topup_required"
    )
    updated = ok(await turn(c, sid, first_proposal["version"], "不够的买", "hr"))
    state = updated["requirement_state"]
    line = state["lines"][0]
    assert (line["topup"], line["topup_limit"]) == ("fill", None)
    assert (line["item_id"], line["quantity"], state["budget_cents"]) == ("ci-seat", 3, 12000)
    again = await prepare(c, sid, updated["version"])
    assert again["status"] == "ready" and again["total_cents"] == 11000
    assert again["budget_cents"] == 12000
    assert again["lines"] == [{"item_id": "ci-seat", "quantity": 3, "reuse": 1, "purchase": 2}]
    assert again["previous"] == {
        "lines": [{"item_id": "ci-seat", "reuse": 2, "purchase": 1}],
        "total_cents": 5500,
    }
    stale_after_fill = await send(
        c, f"/{sid}/submissions", {"confirmation_id": confirmed["confirmation_id"]}, "hr"
    )
    assert stale_after_fill.status_code == 409
    assert stale_after_fill.json()["detail"] == "assistant_proposal_stale_or_expired"
    view = ok(await c["client"].get(f"{BASE}/{sid}", headers=auth("hr")))
    assert view["requirement_state"] == state
    assert not view["submissions"]
