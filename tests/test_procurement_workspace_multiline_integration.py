from uuid import uuid4

import pytest
from core.assistant.service import Conversations

from tests.test_d2_assistant_integration import BASE, new, ok
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_completion_integration import purchased_unassigned
from tests.test_p7_procurement_integration import decide, drive, procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def structured_workspace(c, lines, *, budget=600000, deferred=True, who="emp"):
    # Seed only the upstream structured requirement. Exercise the actual API thereafter.
    sid = await new(c, "procurement", who)
    conversations = Conversations(c["service"])
    payload = {
        "content": "Structured procurement",
        "facts": {},
        "requirement_state": {
            "intent": "purchase",
            "purpose": "Research",
            "budget_cents": budget,
            "deferred_assignment": deferred,
            "lines": lines,
        },
    }
    async with c["service"].connection() as conn:
        await conn.execute(
            "INSERT INTO assistant_turns(session_id,turn_key,input_hash,version,content) "
            "VALUES(%s,%s,%s,1,%s)",
            (
                sid,
                uuid4(),
                "structured-fixture",
                conversations.seal(c["subjects"][who], sid, payload),
            ),
        )
        await conn.execute("UPDATE memory_sessions SET version=1 WHERE id=%s", (sid,))
    return sid, f"{BASE}/{sid}/procurement-workspace"


def confirmed_body(body, price):
    return {
        **body,
        "expected_total_cents": price["total_cents"],
        "quotes": [line["quote"]["quote"] if line["quote"] else None for line in price["lines"]],
        "allocation_digest": price["allocation_digest"],
    }


async def test_missing_line_quantity_is_pending_without_overwriting_the_requirement(procurement):
    c = procurement
    api, owner = c["client"], auth("emp")
    lines = [
        {"item_id": "ci-seat", "quantity": 2, "assignee_ids": ["emp"], "reuse": "preferred"},
        {"item_id": "code-seat", "quantity": None, "assignee_ids": []},
    ]
    sid, path = await structured_workspace(c, lines)
    before = ok(await api.get(f"{BASE}/{sid}", headers=owner))
    assert not before["requirement_state"].get("quantity_pending")

    result = ok(await api.get(path, headers=owner))
    assert result == {
        "version": before["version"],
        "draft": None,
        "request_ref": None,
        "changed_fields": [],
        "pending_quantity_item_ids": ["code-seat"],
    }
    # Nor can a stale client omit the incomplete row to save or quote a partial order.
    body = {
        "expected_version": result["version"],
        "draft": {
            "lines": [
                {"item_id": "ci-seat", "quantity": 2, "assignee_ids": ["emp"], "reuse": True}
            ],
            "purpose": "Research",
            "budget_cents": 600000,
            "assignment_intent": "buy_then_assign",
        },
    }
    for response in (
        await api.put(path, json=body, headers=owner),
        await api.post(path + "/quote", json=body, headers=owner),
    ):
        assert response.status_code == 409
        assert response.json()["detail"] == "assistant_procurement_quantity_unresolved"
    after = ok(await api.get(f"{BASE}/{sid}", headers=owner))
    assert after["version"] == before["version"]
    assert after["requirement_state"] == before["requirement_state"]
    assert after["submissions"] == []


async def test_ordered_workspace_quotes_and_submits_one_aggregated_p7_request(procurement):
    c = procurement
    api, owner = c["client"], auth("emp")
    lines = [
        {"item_id": "ci-seat", "quantity": 2, "assignee_ids": ["emp"]},
        {"item_id": "sandbox-seat", "quantity": 1, "assignee_ids": ["emp"]},
    ]
    sid, path = await structured_workspace(c, lines)
    initial = ok(await api.get(path, headers=owner))
    assert initial["draft"]["lines"] == lines
    assert (await api.get(path, headers=auth("peer"))).status_code == 404
    body = {"expected_version": initial["version"], "draft": initial["draft"]}
    bad = {**body, "draft": {**body["draft"], "lines": lines[::-1]}}
    assert (await api.put(path, json=bad, headers=owner)).status_code == 409
    price = ok(await api.post(path + "/quote", json=body, headers=owner))
    assert [line["item_id"] for line in price["lines"]] == ["ci-seat", "sandbox-seat"]
    assert [line["quote"]["total_cents"] for line in price["lines"]] == [11000, 499900]
    assert price["total_cents"] == 510900
    submit = confirmed_body(body, price)
    before = c["store"].snapshot(c["tenant"])
    headers = {**owner, "Idempotency-Key": str(uuid4())}
    swapped = {**submit, "quotes": submit["quotes"][::-1]}
    assert (await api.post(path + "/submit", json=swapped, headers=headers)).status_code == 403
    assert ok(await api.get("/v1/procurement/requests", headers=owner))["items"] == []
    result = ok(await api.post(path + "/submit", json=submit, headers=headers))
    assert ok(await api.post(path + "/submit", json=submit, headers=headers)) == result
    assert ok(await api.post(path + "/submit/lookup", json=submit, headers=headers)) == result
    conflict = await api.post(path + "/submit/lookup", json=swapped, headers=headers)
    assert conflict.json()["detail"] == "assistant_procurement_workspace_submit_key_conflict"
    assert len(ok(await api.get("/v1/procurement/requests", headers=owner))["items"]) == 1
    approval = ok(
        await api.get(f"/v1/approval-requests/{result['request_ref']['id']}", headers=owner)
    )
    assert approval["snapshot"]["procurement"]["total_cents"] == 510900
    assert [quote["item_id"] for quote in approval["snapshot"]["procurement"]["quotes"]] == [
        "ci-seat",
        "sandbox-seat",
    ]
    assert approval["snapshot"]["procurement"]["high_amount"] is True
    assert [gate["gate_id"] for gate in approval["gates"]] == ["procurement", "finance"]
    view = ok(await api.get(f"{BASE}/{sid}", headers=owner))
    assert view["requirement_state"]["lines"] == lines
    assert c["store"].snapshot(c["tenant"])["orders"] == before["orders"]


async def test_inventory_change_requires_requote_and_only_authorized_product_can_top_up(
    procurement,
):
    c = procurement
    api, owner = c["client"], auth("hr")
    original, order_id = await purchased_unassigned(c)
    lines = [
        {
            "item_id": "ci-seat",
            "quantity": 2,
            "assignee_ids": ["peer", "lead"],
            "reuse": "preferred",
            "topup": "fill",
        },
        {"item_id": "sandbox-seat", "quantity": 1, "assignee_ids": ["hr"]},
    ]
    _, blocked_path = await structured_workspace(
        c, [lines[0], {**lines[1], "reuse": "preferred"}], deferred=False, who="hr"
    )
    blocked_view = ok(await api.get(blocked_path, headers=owner))
    blocked = await api.post(
        blocked_path + "/quote",
        headers=owner,
        json={
            "expected_version": blocked_view["version"],
            "draft": blocked_view["draft"],
        },
    )
    assert blocked.status_code == 409
    assert blocked.json()["detail"] == "assistant_procurement_topup_required"

    _, path = await structured_workspace(c, lines, deferred=False, who="hr", budget=500000)
    initial = ok(await api.get(path, headers=owner))
    body = {"expected_version": initial["version"], "draft": initial["draft"]}
    price = ok(await api.post(path + "/quote", json=body, headers=owner))
    assert [(line["reuse"], line["purchase"]) for line in price["lines"]] == [(2, 0), (0, 1)]
    assert price["lines"][0]["quote"] is None and price["total_cents"] == 499900

    used = ok(
        await api.post(
            f"/v1/procurement/requests/{original['id']}/revise",
            json={
                "text": "Allocate stock",
                "purpose": "Research",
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
            headers={**auth("emp"), "Idempotency-Key": str(uuid4())},
        )
    )
    assert (
        await decide(c, used["id"], used["plan_hash"], "procurement", "lead")
    ).status_code == 200
    assert await drive(c, used["id"]) == "succeeded"
    headers = {**owner, "Idempotency-Key": str(uuid4())}
    stale = await api.post(path + "/submit", json=confirmed_body(body, price), headers=headers)
    assert stale.status_code == 409
    assert stale.json()["detail"] == "assistant_procurement_draft_or_inventory_changed"
    fresh = ok(await api.post(path + "/quote", json=body, headers=owner))
    assert [(line["reuse"], line["purchase"]) for line in fresh["lines"]] == [(1, 1), (0, 1)]
    assert fresh["total_cents"] == 505400
    refused = await api.post(path + "/submit", json=confirmed_body(body, fresh), headers=headers)
    assert refused.status_code == 409
    assert refused.json()["detail"] == "assistant_procurement_over_budget"
    assert ok(await api.get(path, headers=owner)) == initial
