"""P4: real API, PostgreSQL, OPA, MCP receipts and per-resource provider assertions."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from tests.test_asset_inventory_integration import assets, closed, opa_server  # noqa: F401
from tests.test_mcp_asset_integration import setup
from tests.test_p0_p1_http_closure import auth
from tests.test_p3_receipt_boundaries_integration import fresh, remap
from tests.test_stage_workflow_integration import choose

pytestmark = pytest.mark.integration


async def fixture(c):
    await setup(c)
    # The protected unrelated identity is deliberately assigned to a different person.
    for system in ("identity", "code", "ticket", "money"):
        account = c["asset_ids"]["users"][0] if system == "identity" else system + "-0"
        await remap(c, system, account, "emp", "lead")
    c["holder"][0] = c["holder"][0].model_copy(
        update={
            "auth_credentials": [
                v.model_copy(update={"roles": [*v.roles, "security_admin"]})
                if v.user_id == "hr"
                else v
                for v in c["holder"][0].auth_credentials
            ]
        }
    )
    return await fresh(c)


async def body_for(c, snapshot, *, mode="offboarding", selected=None, retain=None, **extra):
    case = dict(
        mode=mode,
        subject_id="emp",
        scope=dict(department_id="front", resources=selected or [], retain=retain or []),
        effective_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
        **extra,
    )
    response = await c["client"].post(
        "/v1/access-lifecycle/cases", headers=auth("security"), json=case
    )
    assert response.status_code == 200, response.text
    value = response.json()
    return {
        k: value[k]
        for k in (
            "schema_version",
            "case_id",
            "version",
            "mode",
            "subject_id",
            "scope",
            "effective_at",
            "source_request",
            "receipts",
        )
    } | dict(
        snapshot_id=snapshot["id"],
        recipient_mapping=[
            dict(
                system="code",
                resource_id="repository:" + c["refs"]["front", "repo_id"],
                account_id="code-2",
            ),
            dict(
                system="ticket",
                resource_id="ticket:" + c["asset_ids"]["tickets"][1],
                account_id="ticket-2",
            ),
        ]
        if mode == "offboarding"
        else [],
    )


async def dry(c, body):
    response = await c["client"].post(
        "/v1/access-lifecycle/dry-run", headers=auth("finance"), json=body
    )
    assert response.status_code == 200, response.text
    return response.json()


async def submit(c, body):
    preview = await dry(c, body)
    assert preview["ready_for_approval"], preview
    response = await c["client"].post(
        "/v1/access-lifecycle/requests",
        headers={**auth("finance"), "Idempotency-Key": str(uuid4())},
        json={
            **body,
            "auto_execute": True,
            "confirmed_plan_digest": preview["confirmation_digest"],
            "auto_confirmation": preview["auto_confirmation"],
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


async def advance(c, row, gate):
    actor = dict(foundation="lead", access="security", finance="plain_finance", identity="hr")[gate]
    response = await choose(c, row, actor, gate)
    assert response.status_code == 200, response.text
    await c["jobs"].run(row["id"])
    response = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("finance"))
    assert response.status_code == 200, response.text
    return response.json()


async def report(c, row):
    response = await c["client"].get(
        f"/v1/access-lifecycle/requests/{row['id']}", headers=auth("finance")
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_normal_handover_and_actual_destinations(assets):  # noqa: F811
    c = assets
    snapshot = await fixture(c)
    body = await body_for(c, snapshot)
    before = c["store"].snapshot(c["tenant"])
    preview = await dry(c, body)
    assert preview["ready_for_approval"], preview
    assert c["store"].snapshot(c["tenant"]) == before
    row = await submit(c, body)
    assert [g["gate_id"] for g in row["gates"]] == ["foundation", "access", "finance", "identity"]
    for gate in ("foundation", "access", "finance", "identity"):
        result = await advance(c, row, gate)
        assert result["status"] != "blocked", result
    state = c["store"].snapshot(c["tenant"])
    uid = c["asset_ids"]["users"][1]
    assert (
        state["tickets"][c["asset_ids"]["tickets"][1]]["assignee_id"] == c["asset_ids"]["users"][2]
    )
    assert c["asset_ids"]["members"][1] not in state["members"]
    assert not state["seats"][c["asset_ids"]["seats"][1]]["active"]
    assert not state["users"][uid]["active"]
    assert not state["mailboxes"][c["asset_ids"]["mailboxes"][1]]["active"]
    assert state["balance_cents"] == before["balance_cents"]
    result = await report(c, row)
    assert result["status"] == "succeeded", result
    owner = next(d for d in result["items"] if d["resource_id"].startswith("repository:"))
    assert owner["actual"]["data"]["owner_account_ids"] == ["code-2"]
    seat = next(d for d in result["items"] if d["resource_id"].startswith("user_binding:"))
    assert seat["actual"]["available_pool"] == 3
    assert seat["actual"]["subscription"]["data"]["renewal"] == "enabled"
    assert seat["actual"]["purchased_cents"] == 300 and seat["actual"]["refunded_cents"] == 0
    assert all(
        d["destination"] in {"retain", "transfer", "revoke", "pending_disposal"}
        for d in result["items"]
    )
    assert all(r["confirmed"] for d in result["items"] for r in d["receipts"])


async def test_mode_and_scope_cannot_be_self_asserted(assets):  # noqa: F811
    c = assets
    body = await body_for(c, await fixture(c))
    denied = await c["client"].post(
        "/v1/access-lifecycle/dry-run",
        headers=auth("finance"),
        json={**body, "mode": "role_change"},
    )
    assert denied.status_code == 403, denied.text
    invalid = await c["client"].post(
        "/v1/access-lifecycle/dry-run", headers=auth("finance"), json={**body, "version": "1"}
    )
    assert invalid.status_code == 422


async def test_receiver_is_target_and_sole_owner_missing_receiver(assets):  # noqa: F811
    c = assets
    body = await body_for(c, await fixture(c))
    body["recipient_mapping"][0]["account_id"] = "code-1"
    assert any("recipient_is_target" in issue for issue in (await dry(c, body))["issues"])
    body["recipient_mapping"] = []
    result = await dry(c, body)
    assert not result["ready_for_approval"]
    assert any("qualified_recipient_required:code/repository:" in i for i in result["issues"])
    assert c["asset_ids"]["members"][1] in c["store"].snapshot(c["tenant"])["members"]


@pytest.mark.parametrize("failure", ["service", "partial", "recipient", "orphan"])
async def test_dry_run_blocks_unsafe_inventory(assets, failure):  # noqa: F811
    from psycopg.types.json import Jsonb

    c = assets
    snapshot = await fixture(c)
    body = await body_for(c, snapshot)
    if failure == "service":
        response = await c["client"].put(
            "/v1/assets/accounts",
            headers=auth("security"),
            json=dict(
                system="code",
                external_id="code-1",
                identity_user_id=c["asset_ids"]["users"][1],
                department_id="front",
                kind="service",
                protected=True,
                expected_version=1,
                receive_eligible=False,
            ),
        )
        assert response.status_code == 200, response.text
        body["snapshot_id"] = (await fresh(c))["id"]
    elif failure == "partial":
        async with c["service"].connection() as conn:
            broken = {**snapshot, "complete": False, "status": "partial"}
            broken["systems"]["ticket"]["complete"] = False
            broken["systems"]["ticket"]["unknown_reasons"] = ["provider_unavailable"]
            await conn.execute(
                "UPDATE asset_inventory_snapshots SET result=%s WHERE id=%s",
                (Jsonb(broken), snapshot["id"]),
            )
    elif failure == "recipient":
        async with c["service"].connection() as conn:
            await conn.execute(
                "UPDATE org_members SET active=false WHERE tenant=%s AND id='peer'", (c["tenant"],)
            )
    else:
        from tests.test_mcp_asset_versions_integration import external_edit

        external_edit(c, "projects", c["refs"]["front", "project_id"], None)
    before = c["store"].snapshot(c["tenant"])
    result = await dry(c, body)
    assert not result["ready_for_approval"], result
    assert result["issues"]
    assert c["store"].snapshot(c["tenant"]) == before


async def test_handover_then_receiver_inactive_keeps_identity_and_records_transfer(assets):  # noqa: F811
    c = assets
    body = await body_for(c, await fixture(c))
    row = await submit(c, body)
    await advance(c, row, "foundation")
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE org_members SET active=false WHERE tenant=%s AND id='peer'", (c["tenant"],)
        )
    result = await advance(c, row, "access")
    assert result["status"] == "blocked", result
    state = c["store"].snapshot(c["tenant"])
    assert c["asset_ids"]["members"][1] in state["members"]
    assert state["users"][c["asset_ids"]["users"][1]]["active"]
    actual = await report(c, row)
    owner = next(d for d in actual["items"] if d["resource_id"].startswith("repository:"))
    assert owner["actual"]["data"]["owner_account_ids"] == ["code-2"]
    assert owner["receipts"][0]["confirmed"]


async def test_grant_fence_and_new_resource_replanning(assets):  # noqa: F811
    from apps.mockcorp.service import MockCorp
    from psycopg.types.json import Jsonb

    c = assets
    body = await body_for(c, await fixture(c))
    row = await submit(c, body)
    uid = c["asset_ids"]["users"][1]
    assert (await choose(c, row, "lead", "foundation")).status_code == 200
    supplier = MockCorp(c["store"], c["store"].settings)
    denied = supplier.execute(
        c["tenant"],
        "ticket.create_ticket",
        dict(project_id=c["refs"]["front", "project_id"], title="new", assignee_id=uid),
        key="fenced-grant",
    )
    assert denied.status == 409 and denied.body["error"]["code"] == "lifecycle_grant_fenced"
    # Explicit external capability-boundary fault: bypass the project's trigger as DB owner.
    # Only in this freshly isolated test database; production code never disables the trigger.
    with c["store"]._connect() as conn:
        state = c["store"].snapshot(c["tenant"])
        added = {**state["tickets"][c["asset_ids"]["tickets"][1]], "id": "external-new"}
        state["tickets"]["external-new"] = added
        conn.execute("ALTER TABLE mockcorp_state DISABLE TRIGGER lifecycle_grant_fence")
        conn.execute(
            "UPDATE mockcorp_state SET state=%s WHERE tenant=%s", (Jsonb(state), c["tenant"])
        )
        conn.execute("ALTER TABLE mockcorp_state ENABLE TRIGGER lifecycle_grant_fence")
    await c["jobs"].run(row["id"])
    result = (
        await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("finance"))
    ).json()
    assert result["status"] == "blocked", result
    assert c["asset_ids"]["members"][1] in c["store"].snapshot(c["tenant"])["members"]
    response = await c["client"].post(
        f"/v1/access-lifecycle/requests/{row['id']}/replan", headers=auth("finance")
    )
    assert response.status_code == 200, response.text
    rebuilt = response.json()
    assert any(
        d["resource_id"] == "ticket:external-new" and d["destination"] == "blocked"
        for d in rebuilt["preview"]["lifecycle"]["dispositions"]
    )
    continuation = rebuilt["request"]
    continuation["recipient_mapping"].append(
        dict(system="ticket", resource_id="ticket:external-new", account_id="ticket-2")
    )
    resumed = await submit(c, continuation)
    assert resumed["id"] != row["id"]
    assert resumed["snapshot"]["lifecycle"]["supersedes"] == row["id"]


async def role_body(c, snapshot):
    selected = [dict(system="code", resource_id="membership:" + c["asset_ids"]["members"][1])]
    retain = [dict(system="money", resource_id="user_binding:" + c["asset_ids"]["seats"][1])]
    return await body_for(c, snapshot, mode="role_change", selected=selected, retain=retain)


@pytest.mark.parametrize("restoration", ["success", "version", "capacity"])
@pytest.mark.parametrize("assets", [{"owners": ["code-2"]}], indirect=True)
async def test_undo_difference_and_preserved_resources(assets, restoration):  # noqa: F811
    from psycopg.types.json import Jsonb

    c = assets
    body = await role_body(c, await fixture(c))
    before = c["store"].snapshot(c["tenant"])
    row = await submit(c, body)
    result = await advance(c, row, "access")
    assert result["status"] == "succeeded", result
    mid = c["store"].snapshot(c["tenant"])
    member = c["asset_ids"]["members"][1]
    assert member not in mid["members"]
    assert mid["seats"] == before["seats"] and mid["users"] == before["users"]
    undo = {**body, "snapshot_id": (await fresh(c))["id"], "undo_request_id": row["id"]}
    restoration_row = await submit(c, undo)
    if restoration == "version":
        # Same ID changed after the restore was approved; keep the provider's newer value.
        # External fault injection uses SQL because controlled granting is correctly fenced.
        with c["store"]._connect() as conn:
            state = c["store"].snapshot(c["tenant"])
            state["members"][member] = {**before["members"][member], "permission": "write"}
            conn.execute("ALTER TABLE mockcorp_state DISABLE TRIGGER lifecycle_grant_fence")
            conn.execute(
                "UPDATE mockcorp_state SET state=%s WHERE tenant=%s", (Jsonb(state), c["tenant"])
            )
            conn.execute("ALTER TABLE mockcorp_state ENABLE TRIGGER lifecycle_grant_fence")
    elif restoration == "capacity":
        with c["store"]._connect() as conn:
            conn.execute(
                "UPDATE mockcorp_state SET state=jsonb_set(state,'{code_seat_limit}','2') "
                "WHERE tenant=%s",
                (c["tenant"],),
            )
    result = await advance(c, restoration_row, "access")
    state = c["store"].snapshot(c["tenant"])
    if restoration == "success":
        assert result["status"] == "succeeded", result
        assert state["members"][member] == before["members"][member]
        restored = await report(c, restoration_row)
        assert restored["items"][0]["receipts"][0]["confirmed"]
    else:
        assert result["status"] == "blocked", result
        assert (state["members"].get(member) or {}).get("permission") == (
            "write" if restoration == "version" else None
        )
    assert state["seats"] == before["seats"] and state["users"] == before["users"]


async def test_formal_exit_never_automatically_reenables_login(assets):  # noqa: F811
    c = assets
    body = await body_for(c, await fixture(c), formally_exited=True)
    row = await submit(c, body)
    for gate in ("foundation", "access", "finance", "identity"):
        result = await advance(c, row, gate)
        assert result["status"] != "blocked", result
    body.update(snapshot_id=(await fresh(c))["id"], undo_request_id=row["id"])
    result = await dry(c, body)
    assert result["status"] == "no_changes", result
    assert all(
        "not_automatically_restorable" in d["reason"] for d in result["lifecycle"]["dispositions"]
    )
    assert not c["store"].snapshot(c["tenant"])["users"][c["asset_ids"]["users"][1]]["active"]


@pytest.mark.parametrize("assets", [{"owners": ["code-2"]}], indirect=True)
async def test_successful_revoke_lost_response_reconciles_once(assets):  # noqa: F811
    from core.tools.gateway import ToolResult
    from core.tools.grant import CallAuthorizer
    from core.tools.mcp_gateway import McpToolGateway

    c = assets
    body = await role_body(c, await fixture(c))

    class LostResponse(McpToolGateway):
        async def call(self, step, arguments, key, *, dry_run=False):
            result = await super().call(step, arguments, key, dry_run=dry_run)
            if not dry_run and result.status == "succeeded" and not result.replayed:
                return ToolResult(status="retryable", code="lost_response", outcome_unknown=True)
            return result

    c["jobs"].gateway_factory = lambda settings, _: LostResponse(
        settings, "Bearer service", authorizer=CallAuthorizer("isolated-grant-secret")
    )
    row = await submit(c, body)
    result = await advance(c, row, "access")
    assert result["status"] == "succeeded", result
    assert c["asset_ids"]["members"][1] not in c["store"].snapshot(c["tenant"])["members"]
    actual = await report(c, row)
    assert sum(len(d["receipts"]) for d in actual["items"]) == 1
    assert not actual["journal"]["steps"][0]["outcome_unknown"]
