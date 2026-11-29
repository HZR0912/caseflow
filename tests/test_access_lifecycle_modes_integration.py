"""Shared engine mode boundaries with actual creation/revocation receipts."""

from datetime import UTC, datetime, timedelta

import pytest

from tests.test_access_lifecycle_integration import advance, body_for, dry, fixture, report, submit
from tests.test_asset_inventory_integration import assets, closed, opa_server  # noqa: F401
from tests.test_p0_p1_http_closure import auth
from tests.test_p3_receipt_boundaries_integration import fresh
from tests.test_stage_workflow_integration import submit_auto

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("assets", [{"owners": ["code-2"]}], indirect=True)
async def test_expired_authorization_is_not_restored(assets):  # noqa: F811
    c = assets
    snapshot = await fixture(c)
    member = c["asset_ids"]["members"][1]
    body = await body_for(
        c,
        snapshot,
        mode="expiry",
        selected=[dict(system="code", resource_id="membership:" + member)],
        authorization_valid_until=(datetime.now(UTC) - timedelta(days=1)).isoformat(),
    )
    row = await submit(c, body)
    result = await advance(c, row, "access")
    assert result["status"] == "succeeded", result
    assert member not in c["store"].snapshot(c["tenant"])["members"]
    actual = await report(c, row)
    assert actual["isolation"]["active"] is False
    undo = await dry(
        c, {**body, "snapshot_id": (await fresh(c))["id"], "undo_request_id": row["id"]}
    )
    assert undo["status"] == "no_changes", undo
    assert all(
        "not_automatically_restorable" in d["reason"] for d in undo["lifecycle"]["dispositions"]
    )
    assert c["store"].snapshot(c["tenant"])["users"][c["asset_ids"]["users"][1]]["active"]


async def test_onboarding_rollback_uses_creation_receipt_and_retains_original_access(assets):  # noqa: F811
    c = assets
    await fixture(c)
    source = await submit_auto(c)
    await advance(c, source, "foundation")
    result = await advance(c, source, "access")
    assert result["status"] == "succeeded", result
    entries = result["execution"]["steps"]
    plan = source["snapshot"]["plan"]["steps"]
    uid = next(
        e["result"]["id"]
        for e in entries
        if next(s for s in plan if s["id"] == e["step_id"])["operation"] == "identity.create_user"
    )
    entry = next(
        e
        for e in entries
        if next(s for s in plan if s["id"] == e["step_id"])["operation"] == "code.invite_member"
    )
    response = await c["client"].put(
        "/v1/assets/accounts",
        headers=auth("security"),
        json=dict(
            system="code",
            external_id="code-new",
            identity_user_id=uid,
            department_id="front",
            kind="personnel",
            protected=False,
            receive_eligible=True,
            expected_version=0,
        ),
    )
    assert response.status_code == 200, response.text
    response = await c["client"].put(
        "/v1/assets/mappings",
        headers=auth("security"),
        json=dict(system="code", external_id="code-new", person_id="emp", expected_version=0),
    )
    assert response.status_code == 200, response.text
    snapshot = await fresh(c)
    body = await body_for(
        c,
        snapshot,
        mode="onboarding_rollback",
        selected=[dict(system="code", resource_id="membership:" + entry["result"]["id"])],
        source_request=source["id"],
        receipts=[dict(key=entry["key"], request_id=source["id"])],
    )
    before = c["store"].snapshot(c["tenant"])
    row = await submit(c, body)
    result = await advance(c, row, "access")
    assert result["status"] == "succeeded", result
    state = c["store"].snapshot(c["tenant"])
    assert entry["result"]["id"] not in state["members"]
    original = c["asset_ids"]["members"][1]
    assert state["members"][original] == before["members"][original]
    assert state["users"] == before["users"] and state["seats"] == before["seats"]
    result = await report(c, row)
    assert any(
        d["resource_id"] == "membership:" + original and d["destination"] == "retain"
        for d in result["items"]
    )
    assert sum(len(d["receipts"]) for d in result["items"]) == 1


async def test_onboarding_source_cannot_continue_allocating_during_rollback(assets):  # noqa: F811
    c = assets
    snapshot = await fixture(c)
    source = await submit_auto(c)
    result = await advance(c, source, "foundation")
    assert result["status"] == "awaiting_approval"
    entry = result["execution"]["steps"][0]
    body = await body_for(
        c,
        snapshot,
        mode="onboarding_rollback",
        selected=[dict(system="identity", resource_id="account:" + entry["result"]["id"])],
        source_request=source["id"],
        receipts=[dict(key=entry["key"], request_id=source["id"])],
    )
    response = await c["client"].post(
        "/v1/access-lifecycle/dry-run", headers=auth("finance"), json=body
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "lifecycle_source_must_be_stopped_before_rollback"
    assert c["store"].snapshot(c["tenant"])["users"][entry["result"]["id"]]["active"]


async def test_departed_person_can_be_reclaimed_without_login_restoration(assets):  # noqa: F811
    c = assets
    body = await body_for(c, await fixture(c), formally_exited=True)
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE org_members SET active=false WHERE tenant=%s AND id='emp'", (c["tenant"],)
        )
    row = await submit(c, body)
    for gate in ("foundation", "access", "finance", "identity"):
        result = await advance(c, row, gate)
        assert result["status"] != "blocked", result
    state = c["store"].snapshot(c["tenant"])
    assert not state["users"][c["asset_ids"]["users"][1]]["active"]
    assert c["asset_ids"]["members"][1] not in state["members"]


async def test_replan_preserves_confirmed_steps_and_financial_facts(assets):  # noqa: F811
    from psycopg.types.json import Jsonb

    c = assets
    body = await body_for(c, await fixture(c))
    row = await submit(c, body)
    for gate in ("foundation", "access", "finance"):
        result = await advance(c, row, gate)
        assert result["status"] != "blocked", result
    before = c["store"].snapshot(c["tenant"])
    with c["store"]._connect() as conn:
        state = c["store"].snapshot(c["tenant"])
        state["tickets"]["external-late"] = {
            **state["tickets"][c["asset_ids"]["tickets"][1]],
            "id": "external-late",
            "assignee_id": c["asset_ids"]["users"][1],
        }
        conn.execute("ALTER TABLE mockcorp_state DISABLE TRIGGER lifecycle_grant_fence")
        conn.execute(
            "UPDATE mockcorp_state SET state=%s WHERE tenant=%s", (Jsonb(state), c["tenant"])
        )
        conn.execute("ALTER TABLE mockcorp_state ENABLE TRIGGER lifecycle_grant_fence")
    result = await advance(c, row, "identity")
    assert result["status"] == "blocked", result
    response = await c["client"].post(
        f"/v1/access-lifecycle/requests/{row['id']}/replan", headers=auth("finance")
    )
    assert response.status_code == 200, response.text
    continuation = response.json()["request"]
    continuation["recipient_mapping"].append(
        dict(system="ticket", resource_id="ticket:external-late", account_id="ticket-2")
    )
    restarted = await submit(c, continuation)
    operations = [s["operation"] for s in restarted["snapshot"]["plan"]["steps"]]
    assert len(operations) == 2
    assert set(operations) == {"identity.soft_disable", "ticket.transfer_assignee"}
    assert "code.transfer_owner" not in operations and "code.revoke_member" not in operations
    for gate in ("foundation", "identity"):
        result = await advance(c, restarted, gate)
        assert result["status"] != "blocked", result
    final = c["store"].snapshot(c["tenant"])
    assert not final["users"][c["asset_ids"]["users"][1]]["active"]
    assert final["tickets"]["external-late"]["assignee_id"] == c["asset_ids"]["users"][2]
    assert final["balance_cents"] == before["balance_cents"]
    actual = await report(c, restarted)
    keys = {r["key"] for d in actual["items"] for r in d["receipts"]}
    assert (
        len(keys) == 6
    )  # original four effects + newly transferred ticket + final identity disable
    assert actual["status"] == "succeeded"
