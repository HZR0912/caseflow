"""Partial procurement retains actual receipts and the aggregate approval amount."""

from uuid import uuid4

import pytest
from core.tools.execution import ExecutionService

from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401
from tests.test_p7_procurement_integration import decide, detail, drive, ledger, quote, submit
from tests.test_p7_procurement_integration import procurement as procurement

pytestmark = pytest.mark.integration


async def test_blocked_procurement_correction_reuses_original_unassigned_stock(procurement):
    c = procurement
    quotes = [
        (await quote(c, item, quantity)).json()
        for item, quantity in (("ci-seat", 1), ("sandbox-seat", 2))
    ]
    body = dict(
        text="采购",
        purpose="部分交付补正",
        expected_total_cents=1005300,
        lines=[
            dict(
                item_id=q["item_id"],
                quantity=q["quantity"],
                quote=q["quote"],
                assignee_ids=["emp"] if q["item_id"] == "ci-seat" else [],
            )
            for q in quotes
        ],
    )
    response = await c["client"].post(
        "/v1/procurement/requests",
        headers={**auth("hr"), "Idempotency-Key": str(uuid4())},
        json=body,
    )
    assert response.status_code == 200, response.text
    parent = response.json()
    for gate, actor in (("procurement", "lead"), ("finance", "finance")):
        assert (await decide(c, parent["id"], parent["plan_hash"], gate, actor)).status_code == 200
        await drive(c, parent["id"])
    current = await detail(c, parent["id"], "hr")
    assert current["status"] == "blocked", current
    before = c["store"].snapshot(c["tenant"])
    returned = await c["client"].post(
        f"/v1/approval-requests/{parent['id']}/return-for-correction",
        headers=auth("finance"),
        json=dict(
            operation_key=str(uuid4()),
            source_version=parent["plan_hash"],
            gate_id="finance",
            reason="补充剩余使用人",
            fields=["assignee_ids"],
        ),
    )
    assert returned.status_code == 200, returned.text
    order = next(o for o in before["orders"].values() if o["item"] == "sandbox-seat")
    revised = await c["client"].post(
        f"/v1/procurement/requests/{parent['id']}/revise",
        headers={
            **auth("hr"),
            "Idempotency-Key": str(uuid4()),
            "Correction-Id": returned.json()["correction"]["id"],
        },
        json=dict(
            text="采购",
            purpose="补充剩余使用人",
            payment_proof=current["revision_scope"]["payment_proof"],
            expected_total_cents=0,
            lines=[
                dict(
                    item_id="sandbox-seat",
                    quantity=2,
                    reuse_order_id=order["id"],
                    assignee_ids=["emp", "peer"],
                )
            ],
        ),
    )
    assert revised.status_code == 200, revised.text
    child = revised.json()
    assert child["gates"][0]["contract"]["candidate_scope"]["amount_cents"] == 1005300
    assert c["store"].snapshot(c["tenant"]) == before
    for gate, actor in (("procurement", "lead"), ("finance", "finance")):
        assert (await decide(c, child["id"], child["plan_hash"], gate, actor)).status_code == 200
        await drive(c, child["id"])
    final = await detail(c, child["id"], "hr")
    assert final["status"] == "succeeded", final
    after = c["store"].snapshot(c["tenant"])
    assert after["orders"] == before["orders"]
    assert after["balance_cents"] == before["balance_cents"]
    assert len(after["seats"]) == 3


@pytest.mark.parametrize("boundary", ["order_1", "bind_1_1"])
async def test_remaining_revision_keeps_paid_delivered_and_aggregate_approval(
    procurement, monkeypatch, boundary
):
    c = procurement
    created = await submit(c, [("sandbox-seat", 1), ("ci-seat", 1)], expected=505400)
    assert created.status_code == 200, created.text
    parent = created.json()
    assert (
        await decide(c, parent["id"], parent["plan_hash"], "procurement", "lead")
    ).status_code == 200
    assert await drive(c, parent["id"]) == "awaiting_approval"
    assert (
        await decide(c, parent["id"], parent["plan_hash"], "finance", "finance")
    ).status_code == 200

    class WorkerExit(BaseException):
        pass

    save = ExecutionService.save

    async def stop_after_saved_receipt(self, conn, journal):
        await save(self, conn, journal)
        if any(e["step_id"] == boundary and e["status"] == "succeeded" for e in journal["steps"]):
            raise WorkerExit()

    with monkeypatch.context() as patch:
        patch.setattr(ExecutionService, "save", stop_after_saved_receipt)
        with pytest.raises(WorkerExit):
            await c["jobs"].run(parent["id"])
    stopped = await c["client"].post(
        f"/v1/approval-requests/{parent['id']}/cancellation",
        headers=auth("emp"),
        json=dict(
            operation_id=str(uuid4()),
            plan_hash=parent["plan_hash"],
            reason="补正剩余采购，保留已发生效果",
        ),
    )
    assert stopped.status_code == 200, stopped.text
    await c["jobs"].run(parent["id"])
    before = c["store"].snapshot(c["tenant"])
    assert len(before["orders"]) == (1 if boundary == "order_1" else 2)
    assert len(before["seats"]) == (0 if boundary == "order_1" else 1)
    current = await detail(c, parent["id"])
    proof = current["revision_scope"]
    assert proof["available"]
    assert proof["paid_cents"] == sum(o["total_cents"] for o in before["orders"].values())
    lines, total = [], 0
    for item in ("sandbox-seat", "ci-seat"):
        order = next((o for o in before["orders"].values() if o["item"] == item), None)
        line = dict(item_id=item, quantity=1, assignee_ids=["emp"])
        if order:
            line["reuse_order_id"] = order["id"]
        else:
            q = (await quote(c, item, 1)).json()
            line["quote"] = q["quote"]
            total += q["total_cents"]
        lines.append(line)
    body = dict(
        text="补正剩余交付",
        purpose="同一需求保留原已付并交付剩余席位",
        expected_total_cents=total,
        lines=lines,
    )
    headers = {**auth("emp"), "Idempotency-Key": str(uuid4())}
    path = f"/v1/procurement/requests/{parent['id']}/revise"
    response = await c["client"].post(path, headers=headers, json=body)
    assert response.status_code == 200, response.text
    child = response.json()
    assert [g["gate_id"] for g in child["gates"]] == ["procurement", "finance"]
    assert child["gates"][0]["contract"]["candidate_scope"]["amount_cents"] == 505400
    assert child["snapshot"]["procurement"]["total_cents"] == total
    assert c["store"].snapshot(c["tenant"]) == before
    assert (
        await decide(c, child["id"], child["plan_hash"], "procurement", "lead")
    ).status_code == 200
    assert await drive(c, child["id"]) == "awaiting_approval"
    assert c["store"].snapshot(c["tenant"]) == before
    assert (
        await decide(c, child["id"], child["plan_hash"], "finance", "finance")
    ).status_code == 200
    assert await drive(c, child["id"]) == "succeeded"
    final = await detail(c, child["id"])
    after = c["store"].snapshot(c["tenant"])
    assert len(after["orders"]) == len(after["seats"]) == 2
    assert not after["refunds"]
    assert all(after["orders"][oid] == o for oid, o in before["orders"].items())
    assert all(after["seats"][sid] == s for sid, s in before["seats"].items())
    assert after["balance_cents"] == 10000000 - 505400
    page = await ledger(c)
    assert page["journal_total_cents"] == page["state_balance_cents"] == after["balance_cents"]
    assert len([e for e in page["items"] if e["entry_type"] == "purchase"]) == 2
    assert final["procurement_result"]["delivered_seats"] == 2
    replay = await c["client"].post(path, headers=headers, json=body)
    assert replay.status_code == 200 and replay.json()["id"] == child["id"]
    assert c["store"].snapshot(c["tenant"]) == after
    original = await detail(c, parent["id"])
    assert original["plan_hash"] == parent["plan_hash"]
    assert all(
        g.get("decision") == current["gates"][i].get("decision")
        for i, g in enumerate(original["gates"])
    )
