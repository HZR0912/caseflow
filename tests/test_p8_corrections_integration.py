"""P8 real HTTP/OPA/PG: returned versions and original-key recovery."""

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from core.errors import ApprovalError

from tests.test_asset_inventory_integration import assets  # noqa: F401
from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401
from tests.test_p7_procurement_integration import procurement, quote  # noqa: F401

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("lost_response", [False, True])
async def test_transfer_correction_reconciles_original_keys_before_remaining_grant(
    closed,  # noqa: F811
    monkeypatch,
    lost_response,
):
    from core.tools.mcp_gateway import McpToolGateway

    from tests.test_p6_dual_scope_integration import at_new_access, reviews
    from tests.test_p6_personnel_integration import confirm, detail
    from tests.test_p6_transfer_boundaries_integration import execution_detail
    from tests.test_stage_workflow_integration import choose

    c = closed
    parent, _, _, _, _, original = await at_new_access(c, "back")
    if lost_response:
        assert (await choose(c, original, "back_emp", "new_access")).status_code == 200
        call = McpToolGateway.call

        class ProcessExit(BaseException):
            pass

        async def crash(gateway, step, *args, **kwargs):
            result = await call(gateway, step, *args, **kwargs)
            if step.operation == "code.grant_member" and result.status == "succeeded":
                raise ProcessExit()
            return result

        with monkeypatch.context() as patch:
            patch.setattr(McpToolGateway, "call", crash)
            with pytest.raises(ProcessExit):
                await c["jobs"].run(original["id"])
        stopped = await c["client"].post(
            f"/v1/approval-requests/{original['id']}/cancel", headers=auth("finance")
        )
    else:
        stopped = await choose(c, original, "back_emp", "new_access", decision="reject")
    assert stopped.status_code == 200, stopped.text
    before = c["store"].snapshot(c["tenant"])
    returned = await c["client"].post(
        f"/v1/personnel/requests/{parent['id']}/return-for-correction",
        headers=auth("hr"),
        json=dict(
            operation_key=str(uuid4()),
            source_version=str(parent["version"]),
            reason="补充目标岗位职责，保留已确认旧岗位差异",
            fields=["text"],
        ),
    )
    assert returned.status_code == 200, returned.text
    cid = returned.json()["correction"]["id"]
    legacy = await c["client"].post(
        f"/v1/personnel/requests/{parent['id']}/replan",
        headers=auth("hr"),
        json=dict(expected_version=parent["version"]),
    )
    assert (
        legacy.status_code == 409
        and legacy.json()["detail"] == "personnel_correction_already_requested"
    )
    body = dict(
        business_type="role_change",
        target_person_id="emp",
        auto_execute=True,
        proposed_effective_at=datetime.now(UTC).isoformat(),
        text="确认目标岗位剩余授权",
        target_department_id="back",
        target_job_role="destination_engineer",
    )
    headers = {**auth("emp"), "Idempotency-Key": str(uuid4()), "Correction-Id": cid}
    invalid = await c["client"].post(
        "/v1/personnel/requests",
        headers=headers,
        json={**body, "target_department_id": "front"},
    )
    assert invalid.status_code == 409
    response = await c["client"].post("/v1/personnel/requests", headers=headers, json=body)
    assert response.status_code == 200, response.text
    child = response.json()
    assert child["status"] == "waiting_hr" and child["execution"] is None
    await c["jobs"].run(original["id"])
    assert c["store"].snapshot(c["tenant"]) == before
    child = await confirm(c, child)
    await c["jobs"].run("personnel:" + child["id"])
    child = await detail(c, child)
    assert child["reason"] is None, child
    child = await reviews(c, child, "back")
    if lost_response:
        assert child["status"] == "completed" and child["execution"] is None, child
        assert c["store"].snapshot(c["tenant"]) == before
    else:
        planned = await execution_detail(c, child["execution"]["id"])
        assert planned["current_gate"] == "new_access"
        assert all(not gate["decision"] for gate in planned["gates"])
        assert [s["operation"] for s in planned["snapshot"]["plan"]["steps"]] == [
            "code.grant_member"
        ]
        assert (await choose(c, planned, "back_emp", "new_access")).status_code == 200
        await c["jobs"].run(planned["id"])
        assert (await detail(c, child))["status"] == "completed"
    async with c["service"].connection() as conn:
        effects = await (
            await conn.execute(
                "SELECT operation,receipt_key FROM mockcorp_asset_effects WHERE request_id=ANY(%s)",
                ([original["id"], *([child["execution"]["id"]] if child["execution"] else [])],),
            )
        ).fetchall()
        versions = await (
            await conn.execute(
                "SELECT id FROM personnel_requests WHERE parent_execution_id=%s", (original["id"],)
            )
        ).fetchall()
    assert len([e for e in effects if e["operation"] == "code.grant_member"]) == 1
    assert len([e for e in effects if e["operation"] == "code.revoke_member"]) == 1
    assert len({e["receipt_key"] for e in effects}) == len(effects)
    assert [v["id"] for v in versions] == [child["id"]]
    preserved = await execution_detail(c, original["id"])
    assert preserved["plan_hash"] == original["plan_hash"]
    assert preserved["status"] == ("cancelled" if lost_response else "rejected")


@pytest.mark.parametrize("entry", ["personnel", "approval"])
async def test_stopped_personnel_correction_executes_only_receipt_proven_remainder(
    assets,  # noqa: F811
    entry,
):
    from tests.test_access_lifecycle_integration import advance, fixture
    from tests.test_p6_personnel_integration import confirm, detail, handover, intake
    from tests.test_stage_workflow_integration import choose

    c = assets
    await fixture(c)
    parent = await handover(c, await confirm(c, await intake(c)))
    original = (
        await c["client"].get(
            "/v1/approval-requests/" + parent["execution"]["id"], headers=auth("finance")
        )
    ).json()
    running = await advance(c, original, "foundation")
    assert running["status"] == "awaiting_approval" and running["current_gate"] == "access"
    parent = await detail(c, parent)
    assert len(parent["execution"]["effects"]) == 2
    original_effects = parent["execution"]["effects"]
    before = c["store"].snapshot(c["tenant"])
    path = f"/v1/personnel/requests/{parent['id']}/return-for-correction"
    command = dict(
        operation_key=str(uuid4()),
        source_version=str(parent["version"]),
        reason="补充剩余回收的说明，保留已确认交接",
        fields=["text"],
    )
    active = await c["client"].post(path, headers=auth("hr"), json=command)
    assert active.status_code == 409
    assert c["store"].snapshot(c["tenant"]) == before
    if entry == "personnel":
        rejected = await choose(c, original, "security", "access", decision="reject")
        assert rejected.status_code == 200, rejected.text
        await c["jobs"].run(original["id"])
        returned = await c["client"].post(path, headers=auth("hr"), json=command)
    else:
        returned = await c["client"].post(
            f"/v1/approval-requests/{original['id']}/return-for-correction",
            headers=auth("security"),
            json={**command, "source_version": original["plan_hash"], "gate_id": "access"},
        )
        await c["jobs"].run(original["id"])
    assert returned.status_code == 200, returned.text
    cid = returned.json()["correction"]["id"]
    projected = await detail(c, parent)
    assert any(r["id"] == cid for r in projected["corrections"])
    assert projected["status"] == "superseded"
    stopped_view = await c["client"].get(
        "/v1/approval-requests/" + original["id"], headers=auth("finance")
    )
    assert stopped_view.status_code == 200, stopped_view.text
    followup = stopped_view.json()["followup"]
    assert followup["action"] == "approval.reconcile"
    assert "security" in followup["candidate_ids"] and "emp" not in followup["candidate_ids"]
    async with c["service"].connection() as conn:
        saved = await (
            await conn.execute(
                "SELECT plan_hash,input_hash,execution_payload FROM approval_requests WHERE id=%s",
                (original["id"],),
            )
        ).fetchone()
    body = dict(
        business_type="offboarding",
        target_person_id="emp",
        auto_execute=True,
        proposed_effective_at=datetime.now(UTC).isoformat(),
        text="核对剩余回收，原交接保留",
    )
    headers = {**auth("emp"), "Idempotency-Key": str(uuid4()), "Correction-Id": cid}
    wrong = await c["client"].post(
        "/v1/personnel/requests", headers=headers, json={**body, "target_person_id": "peer"}
    )
    assert wrong.status_code in {403, 409}
    response = await c["client"].post("/v1/personnel/requests", headers=headers, json=body)
    assert response.status_code == 200, response.text
    child = response.json()
    assert child["status"] == "waiting_hr" and child["execution"] is None
    replay = await c["client"].post("/v1/personnel/requests", headers=headers, json=body)
    assert replay.status_code == 200 and replay.json()["id"] == child["id"]
    duplicate = await c["client"].post(
        "/v1/personnel/requests", headers={**headers, "Idempotency-Key": str(uuid4())}, json=body
    )
    assert duplicate.status_code == 409
    assert c["store"].snapshot(c["tenant"]) == before
    await c["jobs"].run(original["id"])
    child = await confirm(c, child)
    await c["jobs"].run("personnel:" + child["id"])
    child = await detail(c, child)
    assert child["status"] == "waiting_handover_review", child
    assert child["required_recipients"] == []
    reviewed = await c["client"].post(
        f"/v1/personnel/requests/{child['id']}/handover-review",
        headers=auth("lead"),
        json=dict(
            expected_version=child["version"],
            reason="确认原交接收据与剩余回收",
            failure_policy="manual_receipt_bound_restore_preserve_common",
        ),
    )
    assert reviewed.status_code == 200, reviewed.text
    await c["jobs"].run("personnel:" + child["id"])
    child = await detail(c, child)
    assert child["execution"] is not None, child
    new = (
        await c["client"].get(
            "/v1/approval-requests/" + child["execution"]["id"], headers=auth("finance")
        )
    ).json()
    assert all(not gate["decision"] for gate in new["gates"])
    assert c["store"].snapshot(c["tenant"]) == before
    assert not any(
        s["operation"] in {"code.transfer_owner", "ticket.transfer_assignee"}
        for s in new["snapshot"]["plan"]["steps"]
    )
    for gate in new["gates"]:
        result = await advance(c, new, gate["gate_id"])
        assert result["status"] != "blocked", result
    final = await detail(c, child)
    assert final["execution"]["status"] == "succeeded"
    assert len(final["execution"]["effects"]) == 3
    assert len(final["execution"]["retained_effects"]) == 2
    assert all(e["confirmed"] for e in final["execution"]["retained_effects"])
    assert all(
        i["execution_status"] == "confirmed"
        for i in final["checklist"]
        if i["reason"] == "confirmed_previous_effect"
    )
    assert final["corrections"][0]["source_id"] == (
        parent["id"] if entry == "personnel" else original["id"]
    )
    async with c["service"].connection() as conn:
        unchanged = await (
            await conn.execute(
                "SELECT plan_hash,input_hash,execution_payload FROM approval_requests WHERE id=%s",
                (original["id"],),
            )
        ).fetchone()
        linked = await (
            await conn.execute(
                "SELECT id FROM personnel_requests WHERE parent_execution_id=%s", (original["id"],)
            )
        ).fetchall()
    assert unchanged == saved and [r["id"] for r in linked] == [child["id"]]
    old = await detail(c, parent, actor="hr")
    assert old["status"] == "superseded" and old["execution"]["effects"] == original_effects
    state = c["store"].snapshot(c["tenant"])
    assert state["balance_cents"] == before["balance_cents"]
    assert state["orders"] == before["orders"] and state["refunds"] == before["refunds"]


async def procurement_body(c):
    q = await quote(c, "ci-seat", 1)
    assert q.status_code == 200, q.text
    return {
        "text": "采购测试",
        "purpose": "补正前用途",
        "expected_total_cents": 5500,
        "lines": [{"item_id": "ci-seat", "quantity": 1, "quote": q.json()["quote"]}],
        "assignee_ids": ["emp"],
    }


async def test_refund_correction_preserves_payment_and_replays_one_new_refund(procurement):  # noqa: F811
    from tests.test_p7_completion_integration import purchased_unassigned
    from tests.test_p7_operations_integration import finish
    from tests.test_p7_procurement_integration import detail, ledger

    c = procurement
    payment, order_id = await purchased_unassigned(c)
    path = f"/v1/procurement/requests/{payment['id']}/refunds"
    body = dict(order_id=order_id, amount_cents=11000, reason="原退款理由待补充")
    original = await c["client"].post(
        path, headers={**auth("emp"), "Idempotency-Key": str(uuid4())}, json=body
    )
    assert original.status_code == 200, original.text
    source = original.json()
    before = c["store"].snapshot(c["tenant"])
    returned = await c["client"].post(
        f"/v1/approval-requests/{source['id']}/return-for-correction",
        headers=auth("lead"),
        json=dict(
            operation_key=str(uuid4()),
            source_version=source["plan_hash"],
            gate_id=source["current_gate"],
            reason="请补合同退款理由",
            fields=["reason"],
        ),
    )
    assert returned.status_code == 200, returned.text
    cid = returned.json()["correction"]["id"]
    key = str(uuid4())
    headers = {**auth("emp"), "Idempotency-Key": key, "Correction-Id": cid}
    invalid = await c["client"].post(
        path, headers=headers, json={**body, "order_id": "wrong-order"}
    )
    assert (
        invalid.status_code == 409
        and invalid.json()["detail"] == "correction_refund_source_mismatch"
    )
    updated = {**body, "reason": "补充：未开通许可按合同退款"}
    result = await c["client"].post(path, headers=headers, json=updated)
    assert result.status_code == 200, result.text
    new = result.json()
    assert new["id"] != source["id"] and new["status"] == "awaiting_approval"
    assert all(g["decision"] is None for g in new["gates"])
    assert new["corrections"][0]["source_id"] == source["id"]
    assert c["store"].snapshot(c["tenant"]) == before
    dropped = await c["client"].post(
        path, headers={**auth("emp"), "Idempotency-Key": key}, json=updated
    )
    assert dropped.status_code == 409
    duplicate = await c["client"].post(
        path, headers={**headers, "Idempotency-Key": str(uuid4())}, json=updated
    )
    assert duplicate.status_code == 409
    await finish(c, new)
    replay = await c["client"].post(path, headers=headers, json=updated)
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == new["id"] and replay.json()["status"] == "succeeded"
    restored = await c["client"].get(
        f"/v1/procurement/attempts/{key}?correction_id={cid}", headers=auth("emp")
    )
    assert restored.status_code == 200 and restored.json()["id"] == new["id"]
    final = await detail(c, source["id"])
    assert final["status"] == "cancelled" and final["plan_hash"] == source["plan_hash"]
    state = c["store"].snapshot(c["tenant"])
    assert len(state["orders"]) == len(state["refunds"]) == 1 and not state["seats"]
    assert state["balance_cents"] == 10000000
    journal = await ledger(c)
    assert len([e for e in journal["items"] if e["entry_type"] == "refund"]) == 1


@pytest.mark.parametrize("entry", ["create", "revise"])
async def test_returned_procurement_new_plan_atomic_link_and_replay(
    procurement,  # noqa: F811
    entry,
):
    c = procurement
    body = await procurement_body(c)
    key = str(uuid4())
    created = await c["client"].post(
        "/v1/procurement/requests", json=body, headers={**auth("emp"), "Idempotency-Key": key}
    )
    assert created.status_code == 200, created.text
    row = created.json()
    original = c["store"].snapshot(c["tenant"])
    returned_body = {
        "operation_key": str(uuid4()),
        "source_version": row["plan_hash"],
        "gate_id": "procurement",
        "reason": "请补费用用途",
        "fields": ["purpose"],
    }
    path = f"/v1/approval-requests/{row['id']}/return-for-correction"
    denied = await c["client"].post(path, json=returned_body, headers=auth("emp"))
    assert denied.status_code == 403, denied.text
    returned = await c["client"].post(path, json=returned_body, headers=auth("lead"))
    assert returned.status_code == 200, returned.text
    replay = await c["client"].post(path, json=returned_body, headers=auth("lead"))
    assert replay.json() == returned.json()
    cid = returned.json()["correction"]["id"]
    await c["jobs"].run(row["id"])
    assert c["store"].snapshot(c["tenant"]) == original
    bad = await c["client"].post(
        "/v1/procurement/requests",
        json={**body, "expected_total_cents": 1},
        headers={**auth("emp"), "Idempotency-Key": str(uuid4()), "Correction-Id": cid},
    )
    assert bad.status_code == 409, bad.text
    headers = {**auth("emp"), "Idempotency-Key": str(uuid4()), "Correction-Id": cid}
    changed = {**body, "purpose": "研发构建席位明确用途"}
    submit_path = (
        "/v1/procurement/requests"
        if entry == "create"
        else f"/v1/procurement/requests/{row['id']}/revise"
    )
    revised = await c["client"].post(submit_path, json=changed, headers=headers)
    assert revised.status_code == 200, revised.text
    child = revised.json()
    assert child["id"] != row["id"] and child["status"] == "awaiting_approval"
    assert all(not gate["decision"] for gate in child["gates"])
    replay = await c["client"].post(submit_path, json=changed, headers=headers)
    assert replay.status_code == 200 and replay.json()["id"] == child["id"]
    duplicate = await c["client"].post(
        submit_path,
        json=changed,
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert duplicate.status_code == 409
    async with c["service"].connection() as conn:
        gates = await (
            await conn.execute(
                "SELECT revoked_at FROM approval_gates WHERE request_id=%s", (row["id"],)
            )
        ).fetchall()
        assert all(g["revoked_at"] for g in gates)
        linked = await (
            await conn.execute("SELECT * FROM workspace_corrections WHERE id=%s", (cid,))
        ).fetchone()
        assert linked["result_id"] == child["id"]
        audits = await (
            await conn.execute(
                "SELECT action FROM audit_events WHERE tenant=%s AND action LIKE 'workspace.%%'",
                (c["tenant"],),
            )
        ).fetchall()
        assert sorted(a["action"] for a in audits) == [
            "workspace.correction_submitted",
            "workspace.return_for_correction",
        ]
    assert c["store"].snapshot(c["tenant"]) == original
    restored = await c["client"].get("/v1/procurement/attempts/" + key, headers=auth("emp"))
    assert restored.status_code == 200 and restored.json()["id"] == row["id"]
    assert restored.json()["status"] == "cancelled"
    foreign = await c["client"].get("/v1/procurement/attempts/" + key, headers=auth("peer"))
    assert foreign.status_code == 404


@pytest.mark.parametrize("mode", ["offboarding", "role_change"])
async def test_personnel_return_requires_hr_and_new_confirmation(closed, mode):  # noqa: F811
    c = closed
    body = {
        "business_type": mode,
        "target_person_id": "emp",
        "text": "申请办理",
        "auto_execute": True,
        "proposed_effective_at": datetime.now(UTC).isoformat(),
        **(
            {"target_department_id": "back", "target_job_role": "engineer"}
            if mode == "role_change"
            else {}
        ),
    }
    created = await c["client"].post(
        "/v1/personnel/requests",
        json=body,
        headers={**auth("emp"), "Idempotency-Key": str(uuid4())},
    )
    assert created.status_code == 200, created.text
    row = created.json()
    own = row["actions"]
    assert not own["hr_confirm"]["allowed"]
    hr = await c["client"].get("/v1/personnel/requests/" + row["id"], headers=auth("hr"))
    assert hr.json()["actions"]["hr_confirm"]["allowed"]
    assert {s["status"] for s in hr.json()["inventory_summary"]} == {"not_started"}
    returned = await c["client"].post(
        f"/v1/personnel/requests/{row['id']}/return-for-correction",
        headers=auth("hr"),
        json={
            "operation_key": str(uuid4()),
            "source_version": str(row["version"]),
            "reason": "请补事由",
            "fields": ["text"],
        },
    )
    assert returned.status_code == 200, returned.text
    cid = returned.json()["correction"]["id"]
    headers = {**auth("emp"), "Idempotency-Key": str(uuid4()), "Correction-Id": cid}
    attempts = [headers, {**headers, "Idempotency-Key": str(uuid4())}]
    competing = await asyncio.gather(
        *[
            c["client"].post("/v1/personnel/requests", json={**body, "text": "补全事由"}, headers=h)
            for h in attempts
        ]
    )
    assert sorted(r.status_code for r in competing) == [200, 409]
    index = next(i for i, r in enumerate(competing) if r.status_code == 200)
    result, headers = competing[index], attempts[index]
    assert result.status_code == 200, result.text
    assert result.json()["id"] != row["id"] and result.json()["status"] == "waiting_hr"
    assert result.json()["execution"] is None
    assert result.json()["corrections"][0]["source_id"] == row["id"]
    again = await c["client"].post(
        "/v1/personnel/requests", json={**body, "text": "补全事由"}, headers=headers
    )
    assert again.status_code == 200 and again.json()["id"] == result.json()["id"]
    child = result.json()
    second_body = dict(
        operation_key=str(uuid4()),
        source_version=str(child["version"]),
        reason="补充的说明仍缺日期依据",
        fields=["text"],
    )
    second_path = f"/v1/personnel/requests/{child['id']}/return-for-correction"
    second = await c["client"].post(second_path, headers=auth("hr"), json=second_body)
    assert second.status_code == 200, second.text
    assert second.json()["correction"]["source_id"] == child["id"]
    assert second.json()["correction"]["id"] != cid
    replay = await c["client"].post(second_path, headers=auth("hr"), json=second_body)
    assert replay.status_code == 200 and replay.json() == second.json()


async def test_return_and_submission_audit_failure_roll_back_atomically(procurement, monkeypatch):  # noqa: F811
    c = procurement
    body = await procurement_body(c)
    created = await c["client"].post(
        "/v1/procurement/requests",
        json=body,
        headers={**auth("emp"), "Idempotency-Key": str(uuid4())},
    )
    assert created.status_code == 200, created.text
    row = created.json()
    before = c["store"].snapshot(c["tenant"])
    returned_body = dict(
        operation_key=str(uuid4()),
        source_version=row["plan_hash"],
        gate_id="procurement",
        reason="补充事由",
        fields=["purpose"],
    )
    original = c["service"].audit.append

    async def fault(conn, tenant, actor, action, *args, **kwargs):
        await original(conn, tenant, actor, action, *args, **kwargs)
        if action.startswith("workspace."):
            raise ApprovalError(503, "injected_audit_failure")

    path = f"/v1/approval-requests/{row['id']}/return-for-correction"
    with monkeypatch.context() as patch:
        patch.setattr(c["service"].audit, "append", fault)
        failed = await c["client"].post(path, headers=auth("lead"), json=returned_body)
    assert failed.status_code == 503, failed.text
    current = (
        await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("emp"))
    ).json()
    assert current["status"] == "awaiting_approval" and not current["corrections"]
    assert current["gates"] == row["gates"]
    returned = await c["client"].post(path, headers=auth("lead"), json=returned_body)
    assert returned.status_code == 200, returned.text
    cid = returned.json()["correction"]["id"]
    headers = {**auth("emp"), "Idempotency-Key": str(uuid4()), "Correction-Id": cid}
    with monkeypatch.context() as patch:
        patch.setattr(c["service"].audit, "append", fault)
        failed = await c["client"].post("/v1/procurement/requests", headers=headers, json=body)
    assert failed.status_code == 503, failed.text
    async with c["service"].connection() as conn:
        count = await (
            await conn.execute(
                "SELECT count(*) AS n FROM approval_requests WHERE tenant=%s", (c["tenant"],)
            )
        ).fetchone()
        relation = await (
            await conn.execute("SELECT result_id FROM workspace_corrections WHERE id=%s", (cid,))
        ).fetchone()
    assert count["n"] == 1 and relation["result_id"] is None
    assert c["store"].snapshot(c["tenant"]) == before
    replies = await asyncio.gather(
        *[
            c["client"].post("/v1/procurement/requests", headers=headers, json=body)
            for _ in range(2)
        ]
    )
    assert [r.status_code for r in replies] == [200, 200]
    assert replies[0].json()["id"] == replies[1].json()["id"]
    assert c["store"].snapshot(c["tenant"]) == before


async def test_onboarding_correction_reconfirms_same_typed_request(closed):  # noqa: F811
    from tests.test_p5_onboarding_integration import p5_body, submit

    c = closed
    body, _ = await p5_body(c)
    row = await submit(c, body)
    returned = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/return-for-correction",
        headers=auth("lead"),
        json=dict(
            operation_key=str(uuid4()),
            source_version=row["plan_hash"],
            gate_id="foundation",
            reason="补充入职用途",
            fields=["text"],
        ),
    )
    assert returned.status_code == 200, returned.text
    cid = returned.json()["correction"]["id"]
    body = {
        k: v
        for k, v in body.items()
        if k not in {"auto_execute", "auto_confirmation", "confirmed_plan_digest"}
    }
    body["text"] = "为我办理入职账号、邮箱和代码权限，补充研发岗位用途"
    preview = await c["client"].post("/v1/plans/preview", headers=auth("emp"), json=body)
    assert preview.status_code == 200, preview.text
    plan = preview.json()
    assert plan["status"] == "awaiting_approval", plan
    body.update(
        auto_execute=True,
        auto_confirmation=plan["auto_confirmation"],
        confirmed_plan_digest=plan["confirmation_digest"],
    )
    created = await c["client"].post(
        "/v1/approval-requests",
        json=body,
        headers={**auth("emp"), "Idempotency-Key": str(uuid4()), "Correction-Id": cid},
    )
    assert created.status_code == 200, created.text
    assert created.json()["id"] != row["id"]
    assert created.json()["business_type"] == "onboarding"
    assert all(not g["decision"] for g in created.json()["gates"])
    assert created.json()["corrections"][0]["source_id"] == row["id"]


@pytest.mark.parametrize("approved", [False, True])
async def test_reason_bound_cancellation_replay_and_no_future_effect(procurement, approved):  # noqa: F811
    from tests.test_p7_procurement_integration import decide

    c = procurement
    body = await procurement_body(c)
    response = await c["client"].post(
        "/v1/procurement/requests",
        json=body,
        headers={**auth("emp"), "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 200, response.text
    row = response.json()
    if approved:
        response = await decide(c, row["id"], row["plan_hash"], "procurement", "lead")
        assert response.status_code == 200, response.text
    before = c["store"].snapshot(c["tenant"])
    path = f"/v1/approval-requests/{row['id']}/cancellation"
    command = dict(
        operation_id=str(uuid4()), plan_hash=row["plan_hash"], reason="需求已取消，保留已有事实"
    )
    blank = await c["client"].post(path, headers=auth("emp"), json={**command, "reason": " "})
    assert blank.status_code == 422
    wrong = await c["client"].post(
        path, headers=auth("emp"), json={**command, "plan_hash": "0" * 64}
    )
    assert wrong.status_code == 409
    first = await c["client"].post(path, headers=auth("emp"), json=command)
    assert first.status_code == 200 and first.json()["status"] == "cancelled", first.text
    replay = await c["client"].post(path, headers=auth("emp"), json=command)
    assert replay.status_code == 200 and replay.json()["id"] == row["id"]
    conflict = await c["client"].post(
        path, headers=auth("emp"), json={**command, "reason": "改成另一原因"}
    )
    assert conflict.status_code == 409
    await c["jobs"].run(row["id"])
    assert c["store"].snapshot(c["tenant"]) == before
    async with c["service"].connection() as conn:
        gates = await (
            await conn.execute(
                "SELECT revoked_at FROM approval_gates WHERE request_id=%s", (row["id"],)
            )
        ).fetchall()
        events = await (
            await conn.execute(
                "SELECT summary FROM workflow_events WHERE request_id=%s AND status='cancelled'",
                (row["id"],),
            )
        ).fetchall()
    assert all(g["revoked_at"] for g in gates)
    assert len(events) == 1 and events[0]["summary"]["business_reason"] == command["reason"]
