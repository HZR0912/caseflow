"""Assistant quotes, previews and submits through the original P7 business path."""

import json
from copy import deepcopy
from uuid import uuid4

import pytest
from core.assistant.service import Conversations
from core.procurement import supplier
from core.procurement.policy import current_threshold

from tests.test_d2_assistant_integration import BASE, confirm, new, ok, post
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_completion_integration import purchased_unassigned
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration
WHO = "hr"


def row(quantity, ids=(), item="ci-seat", **rules):
    return {"item_id": item, "quantity": quantity, "assignee_ids": list(ids), **rules}


async def seed(c, lines, *, legacy=False, deferred=True, budget=1000000, **extra):
    sid = await new(c, "procurement", WHO)
    state = {
        "intent": "start",
        "deferred_assignment": deferred,
        "purpose": "Nightly builds",
        "budget_cents": budget,
        **(lines[0] if legacy else {"lines": lines}),
        **extra,
    }
    state["draft"] = {
        "purpose": state["purpose"],
        "lines": [
            row(
                line["quantity"],
                line["assignee_ids"],
                line["item_id"],
                reuse=bool(line.get("reuse")),
            )
            for line in lines
        ],
        "exception_reason": "Nightly build capacity",
    }
    payload = {"content": "Draft fixture", "facts": {}, "requirement_state": state}
    async with c["service"].connection() as conn:
        await conn.execute(
            "INSERT INTO assistant_turns(session_id,turn_key,input_hash,version,content) "
            "VALUES(%s,%s,%s,1,%s)",
            (
                sid,
                uuid4(),
                "ux-assignment",
                Conversations(c["service"]).seal(c["subjects"][WHO], sid, payload),
            ),
        )
        await conn.execute("UPDATE memory_sessions SET version=1 WHERE id=%s", (sid,))
    return sid


async def prepare(c, sid, version=1, *, quote=True):
    return await post(
        c, f"/{sid}/procurement-prepare", {"expected_version": version, "quote": quote}, WHO
    )


async def propose(c, sid, request, version=1):
    return await post(
        c,
        f"/{sid}/proposals",
        {
            "expected_version": version,
            "proposal_key": str(uuid4()),
            "request": request,
        },
        WHO,
    )


async def text_quote(c, sid, version=1):
    turn = ok(
        await post(
            c,
            f"/{sid}/turns",
            {
                "expected_version": version,
                "turn_key": str(uuid4()),
                "content": "为当前草稿取正式报价",
            },
            WHO,
        )
    )
    return turn["version"], ok(
        await post(
            c,
            f"/{sid}/runs",
            {
                "expected_version": turn["version"],
                "turn_key": turn["turn_key"],
            },
            WHO,
        )
    )


async def view(c, sid):
    return ok(await c["client"].get(f"{BASE}/{sid}", headers=auth(WHO)))


async def requests(c):
    return ok(await c["client"].get("/v1/procurement/requests", headers=auth(WHO)))["items"]


@pytest.fixture
def quoted(monkeypatch):
    calls = []
    original = supplier.quote

    async def track(client, url, bearer, item, quantity):
        calls.append((item, quantity))
        return await original(client, url, bearer, item, quantity)

    monkeypatch.setattr(supplier, "quote", track)
    return calls


@pytest.mark.parametrize("people", [[], ["emp"], ["emp", "peer"]])
@pytest.mark.parametrize("legacy", [False, True])
async def test_deferred_quote_and_explicit_submit(procurement, quoted, people, legacy):
    c = procurement
    sid = await seed(c, [row(2, people)], legacy=legacy)
    before = c["store"].snapshot(c["tenant"])
    stock = ok(await prepare(c, sid, quote=False))
    assert stock["status"] == "ready"
    assert stock["assignment_lines"] == [
        {
            "item_id": "ci-seat",
            "quantity": 2,
            "assigned": len(people),
            "pending": 2 - len(people),
            "status": "ready",
            "reason": None,
        },
    ]
    assert quoted == []

    version, run = await text_quote(c, sid)
    assert run["status"] == "completed", run
    assert "供应商正式报价" in run["result"]["message"]
    assert f"暂不指定 {2 - len(people)} 席" in run["result"]["message"]
    assert "申请未提交" in run["result"]["message"]
    assert not (await view(c, sid))["submissions"] and await requests(c) == []

    priced = ok(await prepare(c, sid, version))
    assert priced["status"] == "ready" and priced["total_cents"] == 11000
    assert quoted == [("ci-seat", 2), ("ci-seat", 2)]
    req = priced["request"]
    assert req["lines"][0]["assignee_ids"] == people
    tampered = deepcopy(req)
    tampered["lines"][0]["assignee_ids"] = ["lead"]
    invalid = await propose(c, sid, tampered, version)
    assert invalid.status_code == 409
    assert invalid.json()["detail"] == "assistant_procurement_draft_or_inventory_changed"

    proposal = ok(await propose(c, sid, req, version))
    assert proposal["preview"]["ready_for_approval"] is True
    assert await requests(c) == []
    confirmation = await confirm(c, sid, proposal, WHO)
    key = str(uuid4())
    body = {"confirmation_id": confirmation["confirmation_id"]}
    result = ok(await post(c, f"/{sid}/submissions", body, WHO, key))
    assert ok(await post(c, f"/{sid}/submissions", body, WHO, key)) == result
    assert len(await requests(c)) == 1
    current = await view(c, sid)
    assert current["requirement_state"]["deferred_assignment"] is True
    assert len(current["submissions"]) == 1
    assert c["store"].snapshot(c["tenant"]) == before


@pytest.mark.parametrize(
    ("lines", "deferred", "status", "message"),
    [
        ([row(1)], True, "single_unassigned_unsupported", "单席空名单会按本人办理"),
        ([row(1)], False, "single_unassigned_unsupported", "单席空名单会按本人办理"),
        ([row(2, ["emp"])], False, "assignees_pending", "还需指定 1 位使用人"),
        ([row(1, ["emp"]), row(2, ["peer"], "code-seat")], False, "assignees_pending", "code-seat"),
    ],
)
async def test_blocked_quote_does_not_contact_supplier(
    procurement, quoted, lines, deferred, status, message
):
    c = procurement
    sid = await seed(c, lines, deferred=deferred)
    result = ok(await prepare(c, sid))
    assert result["status"] == status
    assert message in result["reason"]
    assert "request" not in result
    invalid = await propose(
        c,
        sid,
        {
            "business_type": "procurement",
            "text": "采购",
            "purpose": "Nightly builds",
            "department_id": "front",
            "lines": lines,
            "expected_total_cents": 0,
        },
    )
    assert invalid.status_code == 409
    assert invalid.json()["detail"] == "assistant_procurement_" + status
    _, run = await text_quote(c, sid)
    assert message in run["result"]["message"]
    assert "未取正式报价" in run["result"]["message"]
    assert quoted == [] and await requests(c) == []


async def test_mixed_reuse_is_row_local_and_only_buys_shortfall(procurement, quoted):
    c = procurement
    _, order = await purchased_unassigned(c)
    quoted.clear()
    mixed = row(3, ["emp"], reuse="preferred", topup="fill")
    other = row(2, ["hr", "lead"], "code-seat")
    sid = await seed(c, [mixed, other])
    denied = ok(await prepare(c, sid))
    assert denied["status"] == "assignees_pending"
    assert denied["lines"][0]["reuse"] == 2
    assert denied["lines"][0]["purchase"] == 1
    assert "还差 1 位" in denied["assignment_lines"][0]["reason"]
    assert denied["assignment_lines"][1]["pending"] == 0 and not quoted

    sid = await seed(c, [{**mixed, "assignee_ids": ["emp", "peer"]}])
    result = ok(await prepare(c, sid))
    assert result["status"] == "ready" and result["total_cents"] == 5500
    assert result["assignment_lines"][0]["pending"] == 1
    assert result["request"]["lines"][0]["reuse_allocations"] == [
        {"order_id": order, "assignee_ids": ["emp", "peer"]},
    ]
    assert quoted == [("ci-seat", 1)]
    assert ok(await propose(c, sid, result["request"]))["preview"]["ready_for_approval"] is True


async def test_zero_budget_blocks_new_purchase_but_allows_full_reuse(procurement, quoted):
    c = procurement
    await purchased_unassigned(c)
    quoted.clear()
    sid = await seed(c, [row(2, ["emp", "peer"], reuse="required")], budget=0)
    reuse = ok(await prepare(c, sid))
    assert reuse["status"] == "ready" and reuse["total_cents"] == reuse["budget_cents"] == 0
    assert "quote" not in reuse["request"]["lines"][0] and not quoted

    sid = await seed(c, [row(2)], budget=0)
    result = ok(await prepare(c, sid))
    assert result["status"] == "over_budget" and result["excess_cents"] == 11000
    assert result["budget_cents"] == 0 and "request" not in result
    _, run = await text_quote(c, sid)
    assert "超过预算" in run["result"]["message"]
    assert len(quoted) == 2


async def test_nonrestored_conditions_are_checked_before_and_after_quote(procurement, quoted):
    c = procurement
    sid = await seed(
        c,
        [row(2)],
        investigation_preconditions=[
            {
                "kind": "min_available",
                "item_id": "ci-seat",
                "department_id": "front",
                "required": 2,
            }
        ],
    )
    before = await prepare(c, sid)
    assert before.status_code == 409
    assert before.json()["detail"] == "assistant_procurement_condition_not_met"
    assert not quoted
    async with c["service"].connection() as conn:
        threshold, version = await current_threshold(conn, c["tenant"])
    sid = await seed(
        c,
        [row(2, item="design-seat")],
        investigation_preconditions=[
            {
                "kind": "below_approval_threshold",
                "threshold_cents": threshold,
                "policy_version": version,
            }
        ],
    )
    after = await prepare(c, sid)
    assert after.status_code == 409
    assert after.json()["detail"] == "assistant_procurement_condition_not_met"
    assert quoted == [("design-seat", 2)]


async def test_conversation_draft_save_rechecks_latest_roster_and_preserves_intent(
    procurement, quoted
):
    c = procurement
    sid = await new(c, "procurement", WHO)
    turn = ok(
        await post(
            c,
            f"/{sid}/turns",
            {
                "expected_version": 0,
                "turn_key": str(uuid4()),
                "content": "办两席 ci-seat，先买后分配，用于研发构建",
            },
            WHO,
        )
    )
    assert turn["requirement_state"]["deferred_assignment"] is True
    saved = ok(
        await post(
            c,
            f"/{sid}/turns",
            {
                "expected_version": turn["version"],
                "turn_key": str(uuid4()),
                "content": "保存采购草稿",
                "facts": {
                    "procurement_draft": json.dumps(
                        {
                            "lines": [row(2, ["emp", "peer"])],
                            "purpose": "研发构建",
                        }
                    )
                },
            },
            WHO,
        )
    )
    assert saved["requirement_state"]["deferred_assignment"] is True
    assert not quoted
    result = ok(await prepare(c, sid, saved["version"]))
    assert result["status"] == "ready" and result["assignment_lines"][0]["pending"] == 0


async def test_immediate_assignment_accepts_a_complete_roster(procurement):
    c = procurement
    sid = await seed(c, [row(2, ["emp", "peer"])], deferred=False)
    priced = ok(await prepare(c, sid))
    assert priced["status"] == "ready"
    assert priced["request"]["lines"][0]["assignee_ids"] == ["emp", "peer"]
    assert ok(await propose(c, sid, priced["request"]))["preview"]["ready_for_approval"] is True


@pytest.mark.parametrize(
    "preconditions",
    [
        {"investigation_required": True},
        {"restored_condition_predicates": [{"kind": "min_available"}]},
    ],
)
async def test_condition_ask_preserves_evidence_recheck_code(procurement, quoted, preconditions):
    sid = await seed(
        procurement, [row(2)], ask={"type": "condition", "question": "请重新核验"}, **preconditions
    )
    result = await prepare(procurement, sid)
    assert result.status_code == 409
    assert result.json()["detail"] == "assistant_observation_changed_new_proposal_required"
    assert not quoted


@pytest.mark.parametrize("restored", [False, True])
@pytest.mark.parametrize("ask", ["purpose", "assignees"])
async def test_purpose_and_roster_asks_preserve_readiness_projection(
    procurement, quoted, restored, ask
):
    needs_purpose = ask == "purpose"
    sid = await seed(
        procurement,
        [row(2, ["emp", "peer"] if needs_purpose else ["emp"])],
        deferred=False,
        restored_requirement=restored,
        purpose="" if needs_purpose else "Nightly builds",
        ask={"type": ask, "question": "请补齐草稿"},
    )
    result = ok(await prepare(procurement, sid))
    assert result["status"] == f"{ask}_pending"
    assert ("用途" if needs_purpose else "使用人") in result["reason"]
    assert result["assignment_lines"][0]["pending"] == (0 if needs_purpose else 1)
    assert "request" not in result and not quoted


@pytest.mark.parametrize("mode", ["preferred", "required"])
async def test_assistant_save_clears_preferred_single_line_rule_aliases(procurement, mode):
    c = procurement
    aliases = {
        "reuse": mode,
        "reuse_mode": mode,
        "shortfall_policy": "block" if mode == "required" else "topup_fill",
        "topup": "none" if mode == "required" else "fill",
        "topup_limit": None if mode == "required" else 2,
    }
    sid = await seed(c, [row(2, reuse=mode)], item_id="ci-seat", quantity=2, **aliases)
    assert (await view(c, sid))["requirement_state"]["reuse"] == mode
    saved = ok(
        await post(
            c,
            f"/{sid}/turns",
            {
                "expected_version": 1,
                "turn_key": str(uuid4()),
                "content": "保存采购草稿",
                "facts": {
                    "procurement_draft": json.dumps(
                        {
                            "lines": [row(2, reuse=False)],
                            "purpose": "Nightly builds",
                        }
                    )
                },
            },
            WHO,
        )
    )
    state = (await view(c, sid))["requirement_state"]
    assert state["deferred_assignment"] is True
    if mode == "preferred":
        assert not aliases.keys() & state.keys()
        assert not aliases.keys() & state["lines"][0].keys()
    else:
        assert state["reuse"] == state["lines"][0]["reuse"] == "required"
    after = ok(await prepare(c, sid, saved["version"]))
    assert after["status"] == ("condition_not_met" if mode == "required" else "ready")


@pytest.mark.parametrize("mode", ["preferred", "required"])
async def test_workspace_save_can_drop_preference_but_not_requirement(procurement, mode):
    c = procurement
    sid = await seed(c, [row(2, reuse=mode)])
    path = f"{BASE}/{sid}/procurement-workspace"
    workspace = ok(await c["client"].get(path, headers=auth(WHO)))
    assert workspace["draft"]["lines"][0]["reuse"] is True
    assert workspace["draft"]["assignment_intent"] == "buy_then_assign"
    workspace["draft"]["lines"][0]["reuse"] = False
    saved = ok(
        await c["client"].put(
            path,
            json={
                "expected_version": workspace["version"],
                "draft": workspace["draft"],
            },
            headers=auth(WHO),
        )
    )
    assert saved["draft"]["lines"][0].get("reuse", False) is (mode == "required")
    after = ok(await prepare(c, sid, saved["version"]))
    assert after["status"] == ("condition_not_met" if mode == "required" else "ready")
