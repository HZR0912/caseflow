"""Transfer approval revocation, conditional supplier failures and fresh replanning."""

from datetime import UTC, datetime

import pytest
from apps.mockcorp.service import MockCorp

from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p6_dual_scope_integration import at_new_access, reviews, setup_transfer
from tests.test_p6_personnel_integration import confirm, detail
from tests.test_stage_workflow_integration import choose

pytestmark = pytest.mark.integration
__all__ = ["closed", "opa_server"]


async def execution_detail(c, eid):
    result = await c["client"].get("/v1/approval-requests/" + eid, headers=auth("finance"))
    assert result.status_code == 200, result.text
    return result.json()


@pytest.mark.parametrize("change", ["reviewer", "template", "receiver", "owner"])
async def test_fresh_valid_target_plan_stops_when_trusted_bindings_change(closed, change):
    c = closed
    row, grant, _, repo = await setup_transfer(c, employee_owner=True)
    row = await reviews(c, row)
    eid = row["execution"]["id"]
    execution = await execution_detail(c, eid)
    assert (await choose(c, execution, "lead", "foundation")).status_code == 200
    before = c["store"].snapshot(c["tenant"])
    if change == "reviewer":
        c["holder"][0] = c["holder"][0].model_copy(
            update={
                "auth_credentials": [
                    i.model_copy(update={"role": "employee", "roles": []})
                    if i.user_id == "lead"
                    else i
                    for i in c["holder"][0].auth_credentials
                ]
            }
        )
    elif change == "template":
        response = await c["client"].put(
            "/v1/onboarding/templates",
            headers=auth("hr"),
            json={
                "department_id": "back",
                "job_role": "destination_engineer",
                "repo_id": repo,
                "project_id": c["refs"]["back", "project_id"],
                "email_domain": "example.com",
                "permission": "read",
                "expected_version": 1,
            },
        )
        assert response.status_code == 200, response.text
    elif change == "receiver":
        # Actual external identity failure after the receiver accepted; not a fake provider.
        uid = before["members"][
            next(
                mid
                for mid, m in before["members"].items()
                if m["user_id"] != grant["external_account_id"]
                and m["repo_id"] == c["refs"]["front", "repo_id"]
            )
        ]["user_id"]
        result = MockCorp(c["store"], c["store"].settings).execute(
            c["tenant"],
            "identity.disable_user",
            {"user_id": uid},
            key="fault-disable-receiver",
            actor="seed:isolated-external-fault",
        )
        assert result.status == 200, result.body
        before = c["store"].snapshot(c["tenant"])
    else:
        # Explicit external metadata revision conflict, never a fabricated business success.
        async with c["service"].connection() as conn:
            await conn.execute(
                "UPDATE mockcorp_asset_metadata SET version=version+1 "
                "WHERE tenant=%s AND system='code' AND resource_id=%s",
                (c["tenant"], c["refs"]["front", "repo_id"]),
            )
    await c["jobs"].run(eid)
    current = await detail(c, row)
    assert current["execution"]["status"] == "blocked", current
    assert current["reason"], current
    assert c["store"].snapshot(c["tenant"]) == before
    async with c["service"].connection() as conn:
        effects = await (
            await conn.execute(
                "SELECT receipt_key FROM mockcorp_asset_effects WHERE request_id=%s", (eid,)
            )
        ).fetchall()
    assert effects == []


async def test_cross_department_owner_handover_precedes_revoke_and_grant(closed):
    c = closed
    row, grant, permanent, repo = await setup_transfer(c, employee_owner=True)
    row = await reviews(c, row)
    eid = row["execution"]["id"]
    for actor, gate in (("lead", "foundation"), ("security", "access"), ("back_emp", "new_access")):
        execution = await execution_detail(c, eid)
        assert execution["current_gate"] == gate, execution
        assert (await choose(c, execution, actor, gate)).status_code == 200
        await c["jobs"].run(eid)
    result = await detail(c, row)
    assert result["status"] == "completed", result
    state = c["store"].snapshot(c["tenant"])
    assert permanent in state["members"] and state["users"][grant["external_account_id"]]["active"]
    assert not any(
        m["user_id"] == grant["external_account_id"] and m["repo_id"] != repo
        for m in state["members"].values()
    )
    async with c["service"].connection() as conn:
        owner = await (
            await conn.execute(
                "SELECT data FROM mockcorp_asset_metadata "
                "WHERE tenant=%s AND system='code' AND resource_id=%s",
                (c["tenant"], c["refs"]["front", "repo_id"]),
            )
        ).fetchone()
        effects = await (
            await conn.execute(
                "SELECT operation,created_at,receipt_key "
                "FROM mockcorp_asset_effects WHERE request_id=%s "
                "ORDER BY created_at",
                (eid,),
            )
        ).fetchall()
    assert owner["data"]["owner_account_ids"] == ["permanent-owner"]
    ops = [e["operation"] for e in effects]
    assert (
        ops.index("code.transfer_owner")
        < ops.index("code.revoke_member")
        < ops.index("code.grant_member")
    )
    assert "ticket.transfer_assignee" in ops and all(e["receipt_key"] for e in effects)


@pytest.mark.parametrize("late_block", [False, True])
async def test_supplier_rechecks_target_owner_and_restore_rechecks_original_term(
    closed, monkeypatch, late_block
):
    from core.tools.mcp_gateway import McpToolGateway

    c = closed
    row, grant, _, repo, before, execution = await at_new_access(c)
    assert (await choose(c, execution, "limited", "new_access")).status_code == 200
    original = McpToolGateway.protocol
    changed = False

    async def race(gateway, operation, *args, **kwargs):
        nonlocal changed
        if operation == "code.grant_member" and not changed:
            changed = True
            owner = before["members"][
                next(mid for mid, m in before["members"].items() if m["repo_id"] == repo)
            ]["user_id"]
            response = MockCorp(c["store"], c["store"].settings).execute(
                c["tenant"],
                "code.set_permission",
                {"repo_id": repo, "user_id": owner, "permission": "read"},
                key="fault-target-owner-change",
                actor="seed:isolated-external-fault",
            )
            assert response.status == 200, response.body
        return await original(gateway, operation, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(McpToolGateway, "protocol", race)
        await c["jobs"].run(execution["id"])
    assert changed
    partial = c["store"].snapshot(c["tenant"])
    current = await detail(c, row)
    assert current["execution"]["status"] == "blocked", current
    assert not any(
        m["repo_id"] == repo and m["user_id"] == grant["external_account_id"]
        for m in partial["members"].values()
    )
    response = await c["client"].post(
        f"/v1/personnel/requests/{row['id']}/recovery",
        headers=auth("finance"),
        json={"expected_version": row["version"]},
    )
    assert response.status_code == 200, response.text
    recovery = response.json()
    assert recovery["status"] == "awaiting_approval", recovery
    restored = await execution_detail(c, recovery["execution_id"])
    assert (await choose(c, restored, "security", "access")).status_code == 200
    if late_block:
        # Time elapse occurs after independent recovery approval; supplier must still reject it.
        async with c["service"].connection() as conn:
            await conn.execute(
                "UPDATE onboarding_temporary_grants SET expires_at=issued_at+interval '1 second' "
                "WHERE id=%s",
                (grant["id"],),
            )
    await c["jobs"].run(restored["id"])
    current = await detail(c, row)
    if late_block:
        assert current["recovery"]["execution_status"] == "blocked", current
        assert current["recovery"]["reason"] and current["next_responsible_person"] == "hr", current
        assert c["store"].snapshot(c["tenant"]) == partial
        repair = await c["client"].post(
            f"/v1/personnel/requests/{row['id']}/replan",
            headers=auth("hr"),
            json={"expected_version": row["version"]},
        )
        assert repair.status_code == 200 and repair.json()["status"] == "waiting_hr", repair.text
    else:
        assert current["status"] == "recovery_completed", current
        state = c["store"].snapshot(c["tenant"])
        original_mid = next(
            mid
            for mid, m in before["members"].items()
            if m["user_id"] == grant["external_account_id"]
        )
        assert state["members"][original_mid] == before["members"][original_mid]
        # Preserve the actual third-party change to the destination owner's permission.
        assert {mid: m for mid, m in state["members"].items() if m["repo_id"] == repo} == {
            mid: m for mid, m in partial["members"].items() if m["repo_id"] == repo
        }
        async with c["service"].connection() as conn:
            ledger = await (
                await conn.execute(
                    "SELECT * FROM onboarding_temporary_grants WHERE request_id=%s",
                    (restored["id"],),
                )
            ).fetchall()
        assert len(ledger) == 1 and ledger[0]["expires_at"] > datetime.now(UTC)
        assert ledger[0]["source_receipt_key"] and ledger[0]["operation"] == "code.restore_asset"
        async with c["service"].connection() as conn:
            original_term = await (
                await conn.execute(
                    "SELECT expires_at FROM onboarding_temporary_grants WHERE id=%s", (grant["id"],)
                )
            ).fetchone()
        assert ledger[0]["expires_at"] == original_term["expires_at"]
        # The restored instance has a new generation/revision and must still be
        # accepted by the existing expiry path, using its actual restore receipt.
        async with c["service"].connection() as conn:
            await conn.execute(
                "UPDATE onboarding_temporary_grants SET expires_at=issued_at+interval '1 second' "
                "WHERE id=%s",
                (ledger[0]["id"],),
            )
        import asyncio

        await asyncio.sleep(1.1)
        authorized = await c["client"].post(
            f"/v1/personnel/temporary-grants/{ledger[0]['id']}/expiry-authorization",
            headers=auth("security"),
            json={"expected_version": ledger[0]["grant_version"]},
        )
        assert authorized.status_code == 200, authorized.text
        from core.access_lifecycle.personnel import stable_id

        pid = stable_id(f"expiry:{ledger[0]['id']}:{ledger[0]['grant_version']}")
        assert "personnel:" + pid in await c["jobs"].due()
        await c["jobs"].run("personnel:" + pid)
        expiry = await detail(c, {"id": pid})
        assert expiry["execution"] and expiry["reason"] is None, expiry
        await c["jobs"].run(expiry["execution"]["id"])
        expired = c["store"].snapshot(c["tenant"])
        assert original_mid not in expired["members"]
        assert expired["users"][grant["external_account_id"]]["active"]


async def test_stopped_transfer_replans_only_unfinished_grant_with_fresh_reviews(closed):
    c = closed
    row, _, _, _, _, execution = await at_new_access(c, "back")
    assert (
        await choose(c, execution, "back_emp", "new_access", decision="reject")
    ).status_code == 200
    await c["jobs"].run(execution["id"])
    old = await execution_detail(c, execution["id"])
    denied = await c["client"].post(
        f"/v1/access-lifecycle/requests/{execution['id']}/replan", headers=auth("finance")
    )
    assert (
        denied.status_code == 409 and denied.json()["detail"] == "personnel_replan_entry_required"
    )
    response = await c["client"].post(
        f"/v1/personnel/requests/{row['id']}/replan",
        headers=auth("hr"),
        json={"expected_version": row["version"]},
    )
    assert response.status_code == 200, response.text
    child = response.json()
    assert child["status"] == "waiting_hr" and not child["execution"]
    child = await confirm(c, child)
    await c["jobs"].run("personnel:" + child["id"])
    child = await detail(c, child)
    assert child["reason"] is None, child
    child = await reviews(c, child, "back")
    assert child["execution"], child
    planned = await execution_detail(c, child["execution"]["id"])
    assert planned["current_gate"] == "new_access", planned
    assert (await choose(c, planned, "back_emp", "new_access")).status_code == 200
    await c["jobs"].run(planned["id"])
    assert (await detail(c, child))["status"] == "completed"
    assert (await detail(c, row))["status"] == "superseded"
    preserved = await execution_detail(c, execution["id"])
    assert preserved["plan_hash"] == old["plan_hash"] and preserved["status"] == old["status"]
    async with c["service"].connection() as conn:
        effects = await (
            await conn.execute(
                "SELECT request_id,operation FROM mockcorp_asset_effects WHERE request_id=ANY(%s)",
                ([execution["id"], planned["id"]],),
            )
        ).fetchall()
    assert [e["operation"] for e in effects if e["request_id"] == planned["id"]] == [
        "code.grant_member"
    ]
    assert len([e for e in effects if e["operation"] == "code.revoke_member"]) == 1


async def test_committed_grant_then_stop_reconciles_forward_without_regrant(closed, monkeypatch):
    from core.tools.mcp_gateway import McpToolGateway

    c = closed
    row, _, _, _, _, execution = await at_new_access(c, "back")
    assert (await choose(c, execution, "back_emp", "new_access")).status_code == 200
    original = McpToolGateway.call

    class ProcessExit(BaseException):
        pass

    async def crash(gateway, step, *args, **kwargs):
        result = await original(gateway, step, *args, **kwargs)
        if step.operation == "code.grant_member" and result.status == "succeeded":
            raise ProcessExit()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(McpToolGateway, "call", crash)
        with pytest.raises(ProcessExit):
            await c["jobs"].run(execution["id"])
    committed = c["store"].snapshot(c["tenant"])
    stopped = await c["client"].post(
        f"/v1/approval-requests/{execution['id']}/cancel", headers=auth("finance")
    )
    assert stopped.status_code == 200, stopped.text
    # The recovery entry must reconcile the original receipt and expose forward repair.
    recovery = await c["client"].post(
        f"/v1/personnel/requests/{row['id']}/recovery",
        headers=auth("finance"),
        json={"expected_version": row["version"]},
    )
    assert recovery.status_code == 200, recovery.text
    assert recovery.json()["reason"] == "role_change_new_grant_committed_reconcile_forward"
    response = await c["client"].post(
        f"/v1/personnel/requests/{row['id']}/replan",
        headers=auth("hr"),
        json={"expected_version": row["version"]},
    )
    assert response.status_code == 200, response.text
    child = await confirm(c, response.json())
    await c["jobs"].run("personnel:" + child["id"])
    child = await detail(c, child)
    assert child["reason"] is None and child["status"] == "waiting_handover_review", child
    child = await reviews(c, child, "back")
    assert child["status"] == "completed" and not child["execution"], child
    assert c["store"].snapshot(c["tenant"]) == committed
    async with c["service"].connection() as conn:
        effects = await (
            await conn.execute(
                "SELECT receipt_key FROM mockcorp_asset_effects "
                "WHERE request_id=%s AND operation='code.grant_member'",
                (execution["id"],),
            )
        ).fetchall()
        person = await (
            await conn.execute(
                "SELECT department_id FROM org_members WHERE tenant=%s AND id='emp'", (c["tenant"],)
            )
        ).fetchone()
    assert len(effects) == 1 and person["department_id"] == "back"
