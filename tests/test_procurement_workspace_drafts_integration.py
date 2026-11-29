import asyncio
from uuid import uuid4

import pytest

from tests.test_d2_assistant_integration import BASE, new, ok, post
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def start_workspace(c, *, quantity=3, budget=165):
    sid = await new(c, "procurement")
    ok(
        await post(
            c,
            f"/{sid}/turns",
            {
                "turn_key": str(uuid4()),
                "expected_version": 0,
                "content": (
                    f"先买 {quantity} 席 ci-seat，人员下周再定，用于研发，预算不超过{budget}元"
                ),
                "facts": {"procurement_item_id": "ci-seat"},
            },
        )
    )
    return sid, f"{BASE}/{sid}/procurement-workspace"


async def test_owned_workbench_roundtrip_rejects_concurrent_save(procurement):
    c = procurement
    api = c["client"]
    sid, path = await start_workspace(c)
    owner = auth("emp")
    orig = ok(await api.get(path, headers=owner))
    assert orig["draft"] == {
        "purpose": "研发",
        "budget_cents": 16500,
        "assignment_intent": "buy_then_assign",
        "lines": [{"item_id": "ci-seat", "quantity": 3, "assignee_ids": []}],
    }
    assert (await api.get(path, headers=auth("peer"))).status_code == 404
    before = c["store"].snapshot(c["tenant"])
    responses = await asyncio.gather(
        *(
            api.put(
                path,
                headers=owner,
                json={
                    "expected_version": orig["version"],
                    "draft": {
                        **orig["draft"],
                        "purpose": purpose,
                    },
                },
            )
            for purpose in ("研发测试", "研发部署")
        )
    )
    assert sorted(r.status_code for r in responses) == [200, 409]
    current = ok(await api.get(path, headers=owner))
    winner = next(r.json() for r in responses if r.status_code == 200)
    assert current == winner and current["version"] > orig["version"]
    conversation = ok(await api.get(f"{BASE}/{sid}", headers=owner))
    assert conversation["requirement_state"]["purpose"] == winner["draft"]["purpose"]
    assert conversation["current_revision"] is None
    assert conversation["submissions"] == []
    assert winner["changed_fields"] == ["purpose"]
    stale = await api.post(
        path + "/quote",
        headers=owner,
        json={"expected_version": orig["version"], "draft": orig["draft"]},
    )
    assert stale.status_code == 409
    assert stale.json()["current_version"] == current["version"]
    assert c["store"].snapshot(c["tenant"]) == before


async def test_active_workspace_submit_recovers_one_original_approval(procurement):
    c = procurement
    api = c["client"]
    sid, path = await start_workspace(c)
    owner = auth("emp")
    initial = ok(await api.get(path, headers=owner))
    demand = {"expected_version": initial["version"], "draft": initial["draft"]}
    before = c["store"].snapshot(c["tenant"])
    price = ok(await api.post(path + "/quote", json=demand, headers=owner))
    assert price["total_cents"] == 16500
    assert ok(await api.get("/v1/procurement/requests", headers=owner))["items"] == []
    body = {**demand, "expected_total_cents": 16500, "quote": price["quote"]}
    keys = (str(uuid4()), str(uuid4()))
    bodies = (body, {**body, "draft": {**body["draft"], "purpose": "另一标签页的用途"}})
    lookup = path + "/submit/lookup"
    not_submitted = await api.post(lookup, json=body, headers={**owner, "Idempotency-Key": keys[0]})
    assert not_submitted.status_code == 404
    assert not_submitted.json()["detail"] == "assistant_procurement_workspace_submit_not_committed"
    responses = await asyncio.gather(
        *(
            api.post(path + "/submit", json=data, headers={**owner, "Idempotency-Key": key})
            for key, data in zip(keys, bodies, strict=True)
        )
    )
    assert sorted(r.status_code for r in responses) == [200, 409]
    result = next(r.json() for r in responses if r.status_code == 200)
    ref = result["request_ref"]
    winner = next(i for i, response in enumerate(responses) if response.status_code == 200)
    winning_key, winning_body = keys[winner], bodies[winner]
    assert (
        ok(
            await api.post(
                lookup,
                json=winning_body,
                headers={
                    **owner,
                    "Idempotency-Key": winning_key,
                },
            )
        )
        == result
    )
    for bad_key in (keys[1 - winner], winning_key):
        conflict = await api.post(
            lookup,
            json=bodies[1 - winner],
            headers={
                **owner,
                "Idempotency-Key": bad_key,
            },
        )
        assert conflict.status_code == 409
        assert "request_ref" not in conflict.json()
    assert (
        ok(
            await api.post(
                path + "/submit",
                json=winning_body,
                headers={**owner, "Idempotency-Key": winning_key},
            )
        )
        == result
    )
    assert ok(await api.get(path, headers=owner))["request_ref"] == ref
    convo = ok(await api.get(f"{BASE}/{sid}", headers=owner))
    assert [entry["request_ref"] for entry in convo["submissions"]] == [ref]
    request = ok(await api.get(f"/v1/approval-requests/{ref['id']}", headers=owner))
    assert request["status"] == "awaiting_approval"
    snapshot = request["snapshot"]["procurement"]
    assert snapshot["quotes"][0]["quantity"] == 3
    assert snapshot["total_cents"] == 16500
    assert snapshot["purpose"] == winning_body["draft"]["purpose"]
    assert not snapshot["assignments"]["ci-seat"]
    assert len(ok(await api.get("/v1/procurement/requests", headers=owner))["items"]) == 1
    after = c["store"].snapshot(c["tenant"])
    assert after["orders"] == before["orders"]
    assert after["balance_cents"] == before["balance_cents"]


async def test_workspace_budget_cannot_be_relaxed_or_replaced_with_reported_total(procurement):
    c = procurement
    api = c["client"]
    _, path = await start_workspace(c, budget=164)
    owner = auth("emp")
    initial = ok(await api.get(path, headers=owner))
    demand = {"expected_version": initial["version"], "draft": initial["draft"]}
    quote = ok(await api.post(path + "/quote", json=demand, headers=owner))
    assert quote["total_cents"] == 16500
    actual = {**demand, "expected_total_cents": 16500, "quote": quote["quote"]}
    for body in (
        actual,
        {**actual, "expected_total_cents": 16400},
        {**actual, "draft": {**actual["draft"], "budget_cents": 16500}},
    ):
        response = await api.post(
            path + "/submit",
            json=body,
            headers={**owner, "Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 409
    assert ok(await api.get(path, headers=owner)) == initial
    assert ok(await api.get("/v1/procurement/requests", headers=owner))["items"] == []


async def test_pending_assignees_in_normal_draft_do_not_authorize_workbench_purchase(procurement):
    import json

    c = procurement
    sid = await new(c, "procurement")
    current = ok(
        await post(
            c,
            f"/{sid}/turns",
            {
                "turn_key": str(uuid4()),
                "expected_version": 0,
                "content": "申请采购 3 席 ci-seat，用于研发，人员待定",
                "facts": {"procurement_item_id": "ci-seat"},
            },
        )
    )
    ok(
        await post(
            c,
            f"/{sid}/turns",
            {
                "turn_key": str(uuid4()),
                "expected_version": current["version"],
                "content": "保存已确定的使用人",
                "facts": {
                    "procurement_draft": json.dumps(
                        {
                            "lines": [
                                {"item_id": "ci-seat", "quantity": 3, "assignee_ids": ["emp"]}
                            ],
                            "purpose": "研发",
                        }
                    )
                },
            },
        )
    )
    path = f"{BASE}/{sid}/procurement-workspace"
    owner = auth("emp")
    value = ok(await c["client"].get(path, headers=owner))
    assert value["draft"]["lines"] == [
        {"item_id": "ci-seat", "quantity": 3, "assignee_ids": ["emp"]}
    ]
    assert value["draft"]["assignment_intent"] == "assign_now"
    response = await c["client"].post(
        path + "/quote",
        headers=owner,
        json={
            "expected_version": value["version"],
            "draft": value["draft"],
        },
    )
    assert response.status_code == 409
    assert ok(await c["client"].get("/v1/procurement/requests", headers=owner))["items"] == []
