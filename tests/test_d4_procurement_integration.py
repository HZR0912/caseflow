"""D4 real PostgreSQL/OPA/worker/supplier, ASGI transport, no model double needed."""

from uuid import uuid4

import pytest

from tests.test_d2_assistant_integration import BASE, ok
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_completion_integration import purchased_unassigned
from tests.test_p7_procurement_integration import decide, detail, drive, ledger, procurement, quote

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def send(c, path, body, who="emp", key=None):
    return await c["client"].post(
        BASE + path, json=body, headers={**auth(who), "Idempotency-Key": key or str(uuid4())}
    )


async def proposal(c, lines, total, who="emp", **extra):
    sid = ok(await send(c, "", {"business_type": "procurement"}, who))["id"]
    before = c["store"].snapshot(c["tenant"])
    ok(
        await send(
            c,
            f"/{sid}/turns",
            {
                "turn_key": str(uuid4()),
                "expected_version": 0,
                "content": "为同事准备设计工具，核对使用人和用途",
            },
            who,
        )
    )
    p = ok(
        await send(
            c,
            f"/{sid}/proposals",
            {
                "proposal_key": str(uuid4()),
                "expected_version": 1,
                "request": {
                    "text": "采购",
                    "purpose": "设计研发工具",
                    "lines": lines,
                    "expected_total_cents": total,
                    **extra,
                },
            },
            who,
        )
    )
    assert p["preview"]["full_plan_preview_ready"] is True
    assert p["preview"]["ready_for_approval"] is True
    assert c["store"].snapshot(c["tenant"]) == before
    return sid, p


async def commit(c, sid, p, who="emp"):
    confirmation = ok(
        await send(
            c,
            f"/{sid}/confirmations",
            {
                "confirmation_key": str(uuid4()),
                "expected_version": p["version"],
                "revision": p["revision"],
                "proposal_digest": p["proposal_digest"],
            },
            who,
        )
    )
    key = str(uuid4())
    result = ok(await send(c, f"/{sid}/submissions", confirmation_input(confirmation), who, key))
    assert (
        ok(await send(c, f"/{sid}/submissions", confirmation_input(confirmation), who, key))
        == result
    )
    return await detail(c, result["request_ref"]["id"], who)


def confirmation_input(confirmation):
    return {"confirmation_id": confirmation["confirmation_id"]}


@pytest.mark.parametrize(
    "item,people,total", [("ci-seat", ["emp"], 5500), ("design-seat", ["emp", "peer"], 519800)]
)
async def test_low_and_high_assistant_preserve_original_gates(procurement, item, people, total):
    c = procurement
    who = "hr" if len(people) > 1 else "emp"
    q = ok(await quote(c, item, len(people), who))
    sid, p = await proposal(
        c,
        [{"item_id": item, "quantity": len(people), "assignee_ids": people, "quote": q["quote"]}],
        total,
        who,
    )
    row = await commit(c, sid, p, who)
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).status_code == 200
    if total >= 500000:
        before = c["store"].snapshot(c["tenant"])
        assert await drive(c, row["id"]) == "awaiting_approval"
        assert c["store"].snapshot(c["tenant"]) == before
        assert not before["orders"] and not before["seats"]
        assert not [e for e in (await ledger(c))["items"] if e["entry_type"] == "purchase"]
        assert (await decide(c, row["id"], row["plan_hash"], "finance", "lead")).status_code == 403
        assert (
            await decide(c, row["id"], row["plan_hash"], "finance", "finance")
        ).status_code == 200
    assert await drive(c, row["id"]) == "succeeded"
    final = await detail(c, row["id"], who)
    assert final["procurement_result"]["status"] == "delivered"
    state = c["store"].snapshot(c["tenant"])
    assert len(state["orders"]) == 1 and sum(s["active"] for s in state["seats"].values()) == len(
        people
    )
    assert state["balance_cents"] == 10000000 - total
    assert (
        sum(-e["amount_cents"] for e in (await ledger(c))["items"] if e["entry_type"] == "purchase")
        == total
    )


async def test_mixed_same_product_and_zero_charge_revision(procurement):
    c = procurement
    _parent, oid = await purchased_unassigned(c)
    # Reuse one of two original seats, buy one seat for a different person in the same line.
    q = ok(await quote(c, "ci-seat", 1, "hr"))
    sid, p = await proposal(
        c,
        [
            {
                "item_id": "ci-seat",
                "quantity": 2,
                "assignee_ids": ["emp", "peer"],
                "quote": q["quote"],
                "reuse_allocations": [{"order_id": oid, "assignee_ids": ["emp"]}],
            }
        ],
        5500,
        "hr",
        exception_reason="明确原许可复用及新增席位业务需要",
    )
    row = await commit(c, sid, p, "hr")
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).status_code == 200
    assert await drive(c, row["id"]) == "succeeded"
    state = c["store"].snapshot(c["tenant"])
    assert len(state["orders"]) == 2 and len(state["seats"]) == 2
    assert state["balance_cents"] == 10000000 - 16500
    assert (await detail(c, row["id"], "hr"))["procurement_result"]["status"] == "delivered"


async def test_original_paid_remainder_uses_successor_and_no_charge(procurement):
    c = procurement
    parent, oid = await purchased_unassigned(c)
    sid, p = await proposal(
        c,
        [{"item_id": "ci-seat", "quantity": 1, "reuse_order_id": oid, "assignee_ids": ["emp"]}],
        0,
        revision_of=parent["id"],
    )
    row = await commit(c, sid, p)
    assert row["id"] != parent["id"]
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).status_code == 200
    assert await drive(c, row["id"]) == "succeeded"
    assert c["store"].snapshot(c["tenant"])["balance_cents"] == 9989000
    assert len([e for e in (await ledger(c))["items"] if e["entry_type"] == "purchase"]) == 1
    assert (await detail(c, parent["id"]))["snapshot"] == parent["snapshot"]


async def test_options_are_owned_and_forged_person_rejected(procurement):
    c = procurement
    sid = ok(await send(c, "", {"business_type": "procurement"}))["id"]
    response = await c["client"].get(BASE + f"/{sid}/procurement-options", headers=auth("emp"))
    assert response.status_code == 200, response.text
    assert {p["id"] for p in response.json()["people"]} == {"emp"}
    assert (
        await c["client"].get(BASE + f"/{sid}/procurement-options", headers=auth("peer"))
    ).status_code == 404
    q = ok(await quote(c, "ci-seat", 1))
    forged = await send(
        c,
        f"/{sid}/proposals",
        {
            "proposal_key": str(uuid4()),
            "expected_version": 0,
            "request": {
                "text": "采购",
                "purpose": "工具",
                "expected_total_cents": 5500,
                "lines": [
                    {
                        "item_id": "ci-seat",
                        "quantity": 1,
                        "quote": q["quote"],
                        "assignee_ids": ["peer"],
                    }
                ],
            },
        },
    )
    assert forged.status_code == 403
    assert not c["store"].snapshot(c["tenant"])["orders"]


@pytest.mark.parametrize("has_license", [False, True])
async def test_model_observation_to_literal_goal_is_advisory(procurement, has_license):
    from tests.test_d3_assistant_integration import ScriptedModel, dynamic, input_turn, install, run

    c = procurement
    if has_license:
        await purchased_unassigned(c)
    before = c["store"].snapshot(c["tenant"])

    def script(context):
        decision = dynamic(context)
        if decision.get("candidate"):
            decision["procurement_goal"] = {
                "quantity_text": "一位",
                "purpose_text": "研发工具",
                "people": [],
                "items": [context["observations"][0]["items"][0]["ref"]],
            }
        return decision

    model = ScriptedModel(script)
    install(c, model)
    sid = ok(await send(c, "", {"business_type": "procurement"}))["id"]
    turn = await input_turn(c, sid, content="为一位同事准备 ci-seat 研发工具")
    result = await run(c, sid, turn)
    assert result["mode"] == "test_model" and result["status"] == "completed", result
    decision = result["result"]["decision"]
    assert decision["candidate"]["action"] == ("reuse_license" if has_license else "request_quote")
    assert decision["procurement_draft"]["quantity"] == 1
    assert decision["procurement_draft"]["item_ids"] == ["ci-seat"]
    assert decision["procurement_draft"]["requires_user_selection"] is True
    assert c["store"].snapshot(c["tenant"]) == before
