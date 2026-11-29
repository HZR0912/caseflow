"""A real advisory-lock collision must reject then accept the same explicit retry."""

from uuid import uuid4

import pytest

from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import detail, drive, procurement, submit

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def test_approval_lock_collision_preserves_operation_key_and_unique_effect(procurement):
    c = procurement
    row = (await submit(c, [("ci-seat", 1)], expected=5500, assignee_ids=["emp"])).json()
    body = dict(
        decision="approve",
        reason="D9 explicit retry",
        plan_hash=row["plan_hash"],
        gate_id=row["current_gate"],
        operation_id=str(uuid4()),
    )
    url = f"/v1/approval-requests/{row['id']}/decision"
    before = c["store"].snapshot(c["tenant"])
    async with c["service"].session(row["id"]):
        response = await c["client"].post(url, headers=auth("lead"), json=body)
        assert response.status_code == 409
        assert response.json()["detail"] == "approval_busy_retry"
        assert c["store"].snapshot(c["tenant"]) == before
    for _ in range(2):
        response = await c["client"].post(url, headers=auth("lead"), json=body)
        assert response.status_code == 200, response.text
    for _ in range(12):
        if await drive(c, row["id"]) == "succeeded":
            break
    final = await detail(c, row["id"])
    assert final["status"] == "succeeded", final
    assert final["business"]["payments"]["confirmed_paid_cents"] == 5500
    assert final["business"]["delivery"]["delivered_seats"] == 1
    after = c["store"].snapshot(c["tenant"])
    assert len(after["orders"]) == 1
    assert after["balance_cents"] == before["balance_cents"] - 5500
