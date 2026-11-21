"""Actual MCP child process, PostgreSQL, OPA and API stage integration."""

from uuid import uuid4

import pytest
from apps.api.auth import subject_from_credential
from core.assets.operations import ASSET_SCHEMAS
from core.tools.grant import CallAuthorizer
from core.tools.mcp_gateway import McpToolGateway
from core.tools.payload import ConstrainedExecutionGrant

from tests.test_asset_inventory_integration import assets, closed, opa_server  # noqa: F401
from tests.test_p0_p1_http_closure import auth
from tests.test_stage_workflow_integration import choose

pytestmark = pytest.mark.integration


async def setup(c):
    settings = c["holder"][0]
    credentials = [
        i.model_copy(update={"roles": [*i.roles, "security_admin"]})
        if i.user_id == "finance"
        else i
        for i in settings.auth_credentials
    ]
    c["holder"][0] = settings.model_copy(
        update={"auth_credentials": credentials, "mockcorp_transport": "mcp_stdio"}
    )
    c["subjects"] = {i.user_id: subject_from_credential(i) for i in credentials}
    identity_id = c["asset_ids"]["users"][1]
    changed = await c["client"].put(
        "/v1/assets/accounts",
        headers=auth("security"),
        json={
            "system": "identity",
            "external_id": identity_id,
            "department_id": "front",
            "identity_user_id": identity_id,
            "kind": "personnel",
            "protected": False,
            "receive_eligible": True,
            "sessions_complete": True,
            "sessions": [{"id": "supported-session", "status": "active"}],
            "expected_version": 1,
        },
    )
    assert changed.status_code == 200, changed.text
    # The receiving person is explicitly registered, not inferred by name.
    for system in ("identity", "code", "ticket", "money"):
        external_id = c["asset_ids"]["users"][2] if system == "identity" else system + "-2"
        retired = await c["client"].put(
            "/v1/assets/mappings",
            headers=auth("security"),
            json=dict(
                system=system,
                external_id=external_id,
                person_id="emp",
                status="retired",
                expected_version=1,
            ),
        )
        assert retired.status_code == 200, retired.text
        linked = await c["client"].put(
            "/v1/assets/mappings",
            headers=auth("security"),
            json=dict(system=system, external_id=external_id, person_id="peer", expected_version=0),
        )
        assert linked.status_code == 200, linked.text
    snapshot = await c["client"].post(
        "/v1/assets/inventories", headers=auth("finance"), json=dict(person_id="emp", page_size=1)
    )
    assert snapshot.status_code == 200, snapshot.text
    assert snapshot.json()["complete"], snapshot.text
    return snapshot.json()


def action(snapshot, op, kind, rid, source, **extra):
    system = op.split(".")[0]
    resource = next(i for i in snapshot["systems"][system]["items"] if i["id"] == kind + ":" + rid)
    return dict(
        operation=op,
        arguments=dict(
            snapshot_id=snapshot["id"],
            person_id=snapshot["person_id"],
            resource_id=resource["id"],
            expected_version=resource["version"],
            source_account_id=source,
            **extra,
        ),
    )


async def submit(c, actions):
    preview = await c["client"].post(
        "/v1/assets/operations/preview", headers=auth("finance"), json=dict(actions=actions)
    )
    assert preview.status_code == 200, preview.text
    body = dict(
        actions=actions,
        auto_execute=True,
        confirmed_plan_digest=preview.json()["confirmation_digest"],
        auto_confirmation=preview.json()["auto_confirmation"],
    )
    row = await c["client"].post(
        "/v1/assets/operations",
        headers={**auth("finance"), "Idempotency-Key": str(uuid4())},
        json=body,
    )
    assert row.status_code == 200, row.text
    return row.json()


async def test_mcp_discovery_and_two_gate_asset_effects(assets):  # noqa: F811
    c = assets
    snapshot = await setup(c)
    gateway = McpToolGateway(
        c["holder"][0], "Bearer service", authorizer=CallAuthorizer("isolated-grant-secret")
    )
    tools = await gateway.protocol(None, {})
    assert set(ASSET_SCHEMAS) <= tools.keys()
    for op, schema in ASSET_SCHEMAS.items():
        assert tools[op].inputSchema == schema.model_json_schema()
    repo = c["refs"]["front", "repo_id"]
    actions = [
        action(
            snapshot,
            "code.transfer_owner",
            "repository",
            repo,
            "code-1",
            receiver_account_id="code-2",
        ),
        action(
            snapshot, "code.revoke_member", "membership", c["asset_ids"]["members"][1], "code-1"
        ),
    ]
    row = await submit(c, actions)
    assert row["candidate_ids"] == ["lead"], row
    assert (await choose(c, row, "security", "access")).status_code == 409
    assert (await choose(c, row, "lead", "foundation")).status_code == 200
    await c["jobs"].run(row["id"])
    middle = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("finance"))
    assert middle.json()["current_gate"] == "access", middle.text
    assert middle.json()["status"] == "awaiting_approval", middle.text
    state = c["store"].snapshot(c["tenant"])
    assert c["asset_ids"]["members"][1] in state["members"]
    async with c["service"].connection() as conn:
        meta = await (
            await conn.execute(
                "SELECT data FROM mockcorp_asset_metadata "
                "WHERE tenant=%s AND system='code' AND resource_id=%s",
                (c["tenant"], repo),
            )
        ).fetchone()
        assert meta["data"]["owner_account_ids"] == ["code-2"]
        effects = await (
            await conn.execute(
                "SELECT operation FROM mockcorp_asset_effects WHERE request_id=%s", (row["id"],)
            )
        ).fetchall()
        assert [e["operation"] for e in effects] == ["code.transfer_owner"]
    opid = str(uuid4())
    assert (await choose(c, row, "security", "access", operation_id=opid)).status_code == 200
    assert (await choose(c, row, "security", "access", operation_id=opid)).status_code == 200
    await c["jobs"].run(row["id"])
    final = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("finance"))
    assert final.json()["status"] == "succeeded", final.text
    assert c["asset_ids"]["members"][1] not in c["store"].snapshot(c["tenant"])["members"]
    async with c["service"].connection() as conn:
        effects = await (
            await conn.execute(
                "SELECT * FROM mockcorp_asset_effects WHERE request_id=%s", (row["id"],)
            )
        ).fetchall()
        assert len(effects) == 2
        for effect in effects:
            receipt = await (
                await conn.execute(
                    "SELECT response FROM mockcorp_receipts WHERE tenant=%s AND key=%s",
                    (c["tenant"], effect["receipt_key"]),
                )
            ).fetchone()
            assert receipt["response"]["result"]["version"] == effect["after_version"]
    print(
        "real MCP subprocess: discovered tools -> Owner transfer -> "
        "independent access gate -> member revoked; two durable receipts"
    )


class CheckedMcpGateway(McpToolGateway):
    """Only observations/fault injection; every write uses the real SDK process."""

    async def call(self, step, arguments, key):
        with self._store._connect() as conn:
            before = conn.execute(
                "SELECT count(*) FROM mockcorp_receipts WHERE tenant=%s", (self.tenant,)
            ).fetchone()[0]
        state = self._store.snapshot(self.tenant)
        preview = await super().call(step, arguments, key, dry_run=True)
        assert preview.status == "previewed", preview
        assert self._store.snapshot(self.tenant) == state
        with self._store._connect() as conn:
            assert (
                conn.execute(
                    "SELECT count(*) FROM mockcorp_receipts WHERE tenant=%s", (self.tenant,)
                ).fetchone()[0]
                == before
            )
        token = self.call_authorization(step, arguments, key)
        changed = {**arguments, "expected_version": "0" * 64}
        denied = await self.protocol(step.operation, changed, token=token, key=key)
        assert denied.status_code == 403
        from core.tools.grant import arguments_digest, sign

        signed = self.authorizer.verify(
            token,
            tenant=self.tenant,
            operation=step.operation,
            arguments=arguments,
            idempotency_key=key,
        )
        forged = sign(
            signed.model_copy(
                update={"arguments_digest": arguments_digest(step.operation, changed)}
            ),
            "isolated-grant-secret",
        )
        denied = await self.protocol(step.operation, changed, token=forged, key=key)
        assert denied.status_code == 403
        result = await super().call(step, arguments, key)
        assert result.status == "succeeded", result
        replay = await super().call(step, arguments, key)
        assert replay.status == "succeeded" and replay.replayed
        return result


@pytest.mark.parametrize(
    "operation",
    ["code.adjust_permission", "money.unbind_seat", "money.rebind_seat", "identity.soft_disable"],
)
async def test_each_asset_write_dry_run_replay_and_business_state(assets, operation):  # noqa: F811
    c = assets
    snapshot = await setup(c)
    free_receiver = None
    if operation == "money.rebind_seat":
        free_receiver = await seed_receiver(c)
    if operation in {"code.adjust_permission", "identity.soft_disable"}:
        foundation = action(
            snapshot,
            "code.transfer_owner",
            "repository",
            c["refs"]["front", "repo_id"],
            "code-1",
            receiver_account_id="code-2",
        )
        access = action(
            snapshot,
            "code.adjust_permission",
            "membership",
            c["asset_ids"]["members"][1],
            "code-1",
            permission="write",
        )
        if operation == "identity.soft_disable":
            access = action(
                snapshot,
                operation,
                "account",
                c["asset_ids"]["users"][1],
                c["asset_ids"]["users"][1],
            )
            session = await c["provider"].post(
                "/v1/identity/sessions/verify",
                headers=auth("emp"),
                json={"account_id": c["asset_ids"]["users"][1], "session_id": "supported-session"},
            )
            assert session.status_code == 200, session.text
    else:
        foundation = action(
            snapshot,
            "ticket.transfer_assignee",
            "ticket",
            c["asset_ids"]["tickets"][1],
            "ticket-1",
            receiver_account_id="ticket-2",
        )
        if operation.startswith("money."):
            access = action(
                snapshot,
                operation,
                "user_binding",
                c["asset_ids"]["seats"][1],
                "money-1",
                **(
                    {"receiver_account_id": "money-free"}
                    if operation.endswith("rebind_seat")
                    else {}
                ),
            )
        else:
            access = action(
                snapshot,
                operation,
                "account",
                c["asset_ids"]["users"][1],
                c["asset_ids"]["users"][1],
            )
            session = await c["provider"].post(
                "/v1/identity/sessions/verify",
                headers=auth("emp"),
                json={"account_id": c["asset_ids"]["users"][1], "session_id": "supported-session"},
            )
            assert session.status_code == 200, session.text
    gateways = []

    def factory(settings, authorization):
        gateway = CheckedMcpGateway(
            settings, "Bearer service", authorizer=CallAuthorizer("isolated-grant-secret")
        )
        gateway._store = c["store"]
        gateways.append(gateway)
        return gateway

    c["jobs"].gateway_factory = factory
    row = await submit(c, [foundation, access])
    balance = c["store"].snapshot(c["tenant"])["balance_cents"]
    assert (await choose(c, row, "lead", "foundation")).status_code == 200
    await c["jobs"].run(row["id"])
    approver = "plain_finance" if operation.startswith("money.") else "security"
    if operation.startswith("money."):
        assert (await choose(c, row, "security", "access")).status_code == 403
    decision = await choose(c, row, approver, "access")
    assert decision.status_code == 200, decision.text
    await c["jobs"].run(row["id"])
    final = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("finance"))
    assert final.json()["status"] == "succeeded", final.text
    state = c["store"].snapshot(c["tenant"])
    assert state["balance_cents"] == balance and not state["refunds"]
    if operation == "code.adjust_permission":
        assert state["members"][c["asset_ids"]["members"][1]]["permission"] == "write"
    elif operation.startswith("money."):
        seat = state["seats"][c["asset_ids"]["seats"][1]]
        assert seat["active"] is operation.endswith("rebind_seat")
        if seat["active"]:
            assert seat["user_id"] == free_receiver
        assert state["orders"][c["asset_ids"]["orders"][1]]["refunded_cents"] == 0
    else:
        assert not state["users"][c["asset_ids"]["users"][1]]["active"]
        session = await c["provider"].post(
            "/v1/identity/sessions/verify",
            headers=auth("emp"),
            json={"account_id": c["asset_ids"]["users"][1], "session_id": "supported-session"},
        )
        assert session.status_code == 403
    assert len(gateways) == 2


async def seed_receiver(c):
    from apps.mockcorp.service import MockCorp

    # Isolated supplier initialization through existing domain + registry APIs.
    reply = MockCorp(c["store"], c["store"].settings).execute(
        c["tenant"],
        "identity.create_user",
        {"username": "free_receiver", "display_name": "Explicit receiver"},
        key="seed-free-receiver",
    )
    assert reply.status == 201
    uid = reply.body["result"]["id"]
    account = await c["client"].put(
        "/v1/assets/accounts",
        headers=auth("security"),
        json={
            "system": "money",
            "external_id": "money-free",
            "department_id": "front",
            "identity_user_id": uid,
            "kind": "personnel",
            "protected": False,
            "receive_eligible": True,
            "sessions_complete": True,
            "expected_version": 0,
        },
    )
    assert account.status_code == 200, account.text
    link = await c["client"].put(
        "/v1/assets/mappings",
        headers=auth("security"),
        json={
            "system": "money",
            "external_id": "money-free",
            "person_id": "peer",
            "expected_version": 0,
        },
    )
    assert link.status_code == 200, link.text
    return uid


async def bound(c, row, gate_id):
    async with c["service"].connection() as conn:
        saved = await c["service"].row(conn, row["id"], c["subjects"]["finance"])
        gate = await (
            await conn.execute(
                "SELECT credential FROM approval_gates WHERE request_id=%s AND gate_id=%s",
                (row["id"], gate_id),
            )
        ).fetchone()
        journal = await (
            await conn.execute(
                "SELECT journal FROM execution_runs WHERE request_id=%s", (row["id"],)
            )
        ).fetchone()
    grant = ConstrainedExecutionGrant.model_validate_json(
        c["service"].cipher.fernet.decrypt(gate["credential"].encode())
    )
    plan = c["service"].cipher.open(saved["execution_payload"], c["tenant"], row["id"])
    gateway = McpToolGateway(
        c["holder"][0], "Bearer service", authorizer=CallAuthorizer("isolated-grant-secret")
    )
    gateway.bind(grant, plan, journal["journal"])
    return gateway, plan


async def test_mcp_scoped_inventory_preview_and_unsigned_denial(assets):  # noqa: F811
    from core.assets.contracts import InventoryRequest

    from tests.test_stage_workflow_integration import auto_body

    c = assets
    snapshot = await setup(c)
    _scope, token = await c["inventory"].issue(
        c["subjects"]["finance"], InventoryRequest(person_id="emp", page_size=1)
    )
    gateway = McpToolGateway(c["holder"][0], "Bearer finance")
    observed = await gateway.protocol(
        "inventory.page",
        dict(person_id="emp", system="code", page_size=1, cursor=None),
        token=token,
    )
    assert observed.status_code == 200 and len(observed.json()["items"]) == 1
    wrong = await gateway.protocol(
        "inventory.page",
        dict(person_id="back_emp", system="code", page_size=1, cursor=None),
        token=token,
    )
    assert wrong.status_code == 403
    await auto_body(c)
    payload, headers = c["preview_calls"][-1]
    employee = McpToolGateway(c["holder"][0], "Bearer emp")
    before = c["store"].snapshot(c["tenant"])
    preview = await employee.protocol(
        "plan.preview", payload, token=headers["x-caseflow-preview-authorization"]
    )
    assert preview.status_code == 200 and preview.json()["dry_run"] is True
    p = action(
        snapshot, "code.revoke_member", "membership", c["asset_ids"]["members"][1], "code-1"
    )["arguments"]
    for bearer in ("Bearer emp", "Bearer service"):
        denied = await McpToolGateway(c["holder"][0], bearer).protocol(
            "code.revoke_member", p, key="unsigned"
        )
        assert denied.status_code == 403
    assert c["store"].snapshot(c["tenant"]) == before


class ExitAfterCommitGateway(McpToolGateway):
    async def call(self, step, arguments, key):
        self.exit_after_commit = True
        result = await super().call(step, arguments, key)
        assert result.outcome_unknown and result.code == "mcp_transport_error"
        return result


async def test_mcp_process_exit_after_commit_recovers_original_receipt(assets):  # noqa: F811
    c = assets
    snapshot = await setup(c)
    actions = [
        action(
            snapshot,
            "code.transfer_owner",
            "repository",
            c["refs"]["front", "repo_id"],
            "code-1",
            receiver_account_id="code-2",
        ),
        action(
            snapshot, "code.revoke_member", "membership", c["asset_ids"]["members"][1], "code-1"
        ),
    ]
    c["jobs"].gateway_factory = lambda settings, _: ExitAfterCommitGateway(
        settings, "Bearer service", authorizer=CallAuthorizer("isolated-grant-secret")
    )
    row = await submit(c, actions)
    assert (await choose(c, row, "lead", "foundation")).status_code == 200
    await c["jobs"].run(row["id"])
    middle = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("finance"))
    assert middle.json()["current_gate"] == "access", middle.text
    assert middle.json()["execution"]["steps"][0]["attempts"] == 1
    async with c["service"].connection() as conn:
        effects = await (
            await conn.execute(
                "SELECT receipt_key FROM mockcorp_asset_effects WHERE request_id=%s", (row["id"],)
            )
        ).fetchall()
        assert len(effects) == 1
    assert (await choose(c, row, "security", "access")).status_code == 200
    # Fresh gateway/server process after crash, no extension of the persisted grant.
    c["jobs"].gateway_factory = None
    await c["jobs"].run(row["id"])
    final = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("finance"))
    assert final.json()["status"] == "succeeded", final.text
    async with c["service"].connection() as conn:
        effects = await (
            await conn.execute(
                "SELECT receipt_key FROM mockcorp_asset_effects WHERE request_id=%s", (row["id"],)
            )
        ).fetchall()
        assert len(effects) == 2


async def finish(c, row, access="security"):
    first = await choose(c, row, "lead", "foundation")
    assert first.status_code == 200, first.text
    await c["jobs"].run(row["id"])
    second = await choose(c, row, access, "access")
    assert second.status_code == 200, second.text
    await c["jobs"].run(row["id"])
    result = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("finance"))
    assert result.json()["status"] == "succeeded", result.text


@pytest.mark.parametrize("system", ["code", "ticket", "money", "identity"])
@pytest.mark.parametrize("legacy_evidence", [False, True])
async def test_controlled_restore_uses_success_receipt_and_current_versions(
    assets,  # noqa: F811
    system,
    legacy_evidence,
):
    c = assets
    snapshot = await setup(c)
    owner = action(
        snapshot,
        "code.transfer_owner",
        "repository",
        c["refs"]["front", "repo_id"],
        "code-1",
        receiver_account_id="code-2",
    )
    ticket = action(
        snapshot,
        "ticket.transfer_assignee",
        "ticket",
        c["asset_ids"]["tickets"][1],
        "ticket-1",
        receiver_account_id="ticket-2",
    )
    revoke = action(
        snapshot, "code.revoke_member", "membership", c["asset_ids"]["members"][1], "code-1"
    )
    seat = action(
        snapshot, "money.unbind_seat", "user_binding", c["asset_ids"]["seats"][1], "money-1"
    )
    disable = action(
        snapshot,
        "identity.soft_disable",
        "account",
        c["asset_ids"]["users"][1],
        c["asset_ids"]["users"][1],
    )
    initial = {
        "code": [owner, revoke],
        "ticket": [ticket, seat],
        "money": [ticket, seat],
        "identity": [owner, disable],
    }[system]
    row = await submit(c, initial)
    await finish(c, row, "plain_finance" if system in {"money", "ticket"} else "security")
    effects = await c["client"].get(
        f"/v1/assets/operations/{row['id']}/effects", headers=auth("finance")
    )
    assert effects.status_code == 200, effects.text
    source = next(
        e
        for e in effects.json()["items"]
        if e["system"] == system and (system != "code" or e["operation"] == "code.revoke_member")
    )
    if legacy_evidence:
        # Explicit pre-0016 fixture conversion, never a successful business path.
        # Historical effects and receipts lacked account bindings; no hash/diff is rewritten.
        async with c["service"].connection() as conn:
            await conn.execute(
                "UPDATE mockcorp_asset_effects SET object_bindings=NULL "
                "WHERE tenant=%s AND receipt_key=%s",
                (c["tenant"], source["receipt_key"]),
            )
            await conn.execute(
                "UPDATE mockcorp_receipts SET response=response-'object_bindings' "
                "WHERE tenant=%s AND key=%s",
                (c["tenant"], source["receipt_key"]),
            )
    fresh = await c["client"].post(
        "/v1/assets/inventories", headers=auth("finance"), json={"person_id": "emp", "page_size": 1}
    )
    assert fresh.status_code == 200 and fresh.json()["complete"], fresh.text
    fresh = fresh.json()
    foundation = (
        action(
            fresh,
            "code.transfer_owner",
            "repository",
            c["refs"]["front", "repo_id"],
            "code-1",
            receiver_account_id="code-2",
        )
        if system in {"ticket", "money"}
        else action(
            fresh,
            "ticket.transfer_assignee",
            "ticket",
            c["asset_ids"]["tickets"][1],
            "ticket-1",
            receiver_account_id="ticket-2",
        )
    )
    restore = {
        "operation": system + ".restore_asset",
        "arguments": {
            "snapshot_id": fresh["id"],
            "person_id": "emp",
            "resource_id": source["resource_id"],
            "expected_version": source["after_version"],
            "source_account_id": c["asset_ids"]["users"][1]
            if system == "identity"
            else system + "-1",
            "source_key": source["receipt_key"],
            "source_request_id": row["id"],
        },
    }
    c["jobs"].gateway_factory = lambda settings, _: checked_gateway(c, settings)
    restored = await submit(c, [foundation, restore])
    await finish(c, restored, "plain_finance" if system == "money" else "security")
    state = c["store"].snapshot(c["tenant"])
    if system == "code":
        assert c["asset_ids"]["members"][1] in state["members"]
    elif system == "ticket":
        assert (
            state["tickets"][c["asset_ids"]["tickets"][1]]["assignee_id"]
            == c["asset_ids"]["users"][1]
        )
    elif system == "money":
        assert state["seats"][c["asset_ids"]["seats"][1]]["active"]
        assert not state["refunds"]
    else:
        assert state["users"][c["asset_ids"]["users"][1]]["active"]
        session = await c["provider"].post(
            "/v1/identity/sessions/verify",
            headers=auth("emp"),
            json={"account_id": c["asset_ids"]["users"][1], "session_id": "supported-session"},
        )
        assert session.status_code == 403  # No resurrection of revoked sessions.


def checked_gateway(c, settings):
    gateway = CheckedMcpGateway(
        settings, "Bearer service", authorizer=CallAuthorizer("isolated-grant-secret")
    )
    gateway._store = c["store"]
    return gateway


async def test_mcp_forgery_scope_expiry_old_grant_and_version_denials(assets):  # noqa: F811
    import time

    from apps.mockcorp.service import MockCorp
    from core.tools.grant import sign

    c = assets
    snapshot = await setup(c)
    actions = [
        action(
            snapshot,
            "code.transfer_owner",
            "repository",
            c["refs"]["front", "repo_id"],
            "code-1",
            receiver_account_id="code-2",
        ),
        action(
            snapshot,
            "code.adjust_permission",
            "membership",
            c["asset_ids"]["members"][1],
            "code-1",
            permission="read",
        ),
    ]
    checks = []

    class ProbedGateway(McpToolGateway):
        async def call(self, step, arguments, key):
            token = self.call_authorization(step, arguments, key)
            call = self.authorizer.verify(
                token,
                tenant=self.tenant,
                operation=step.operation,
                arguments=arguments,
                idempotency_key=key,
            )
            mutations = [
                {"tenant": "another"},
                {"request_id": "another"},
                {"plan_hash": "0" * 64},
                {"plan_version": 1},
                {
                    "gate_id": "access" if self.grant.gate_id == "foundation" else "foundation",
                    "stage_id": "access" if self.grant.gate_id == "foundation" else "foundation",
                },
                {"expires_at": time.time() - 1},
                {"step_id": "not_approved"},
            ]
            for mutation in mutations:
                bad = sign(call.model_copy(update=mutation), "isolated-grant-secret")
                response = await self.protocol(step.operation, arguments, token=bad, key=key)
                assert response.status_code == 403, response.text
                checks.append(mutation)
            changed = (
                {**arguments, "receiver_account_id": "code-0"}
                if step.operation.endswith("transfer_owner")
                else {**arguments, "permission": "write"}
            )
            response = await self.protocol(step.operation, changed, token=token, key=key)
            assert response.status_code == 403
            if step.operation == "code.adjust_permission":
                reply = MockCorp(c["store"], c["store"].settings).execute(
                    c["tenant"],
                    "code.set_permission",
                    {
                        "repo_id": c["refs"]["front", "repo_id"],
                        "user_id": c["asset_ids"]["users"][1],
                        "permission": "write",
                    },
                    key="external-permission-change",
                )
                assert reply.status == 200
                response = await self.protocol(step.operation, arguments, token=token, key=key)
                assert (
                    response.status_code == 409
                    and response.json()["error"]["code"] == "asset_version_conflict"
                ), response.text
                return await super().call(step, arguments, key)
            return await super().call(step, arguments, key)

    c["jobs"].gateway_factory = lambda settings, _: ProbedGateway(
        settings, "Bearer service", authorizer=CallAuthorizer("isolated-grant-secret")
    )
    row = await submit(c, actions)
    assert (await choose(c, row, "lead", "foundation")).status_code == 200
    await c["jobs"].run(row["id"])
    assert (await choose(c, row, "security", "access")).status_code == 200
    await c["jobs"].run(row["id"])
    final = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("finance"))
    assert final.json()["status"] == "blocked", final.text
    assert len(checks) == 14
    assert (
        c["store"].snapshot(c["tenant"])["members"][c["asset_ids"]["members"][1]]["permission"]
        == "write"
    )
    async with c["service"].connection() as conn:
        effects = await (
            await conn.execute(
                "SELECT operation FROM mockcorp_asset_effects WHERE request_id=%s", (row["id"],)
            )
        ).fetchall()
        assert [e["operation"] for e in effects] == ["code.transfer_owner"]
    for who in ("other", "back_emp", "emp"):
        forbidden = await c["client"].get(
            f"/v1/assets/operations/{row['id']}/effects", headers=auth(who)
        )
        assert forbidden.status_code in {403, 404}


@pytest.mark.parametrize(
    "change", ["revoked", "expired", "incomplete", "receiver", "protected", "opa"]
)
async def test_mcp_blocks_writes_without_current_qualified_scope(assets, change):  # noqa: F811
    from apps.mockcorp.service import MockCorp

    c = assets
    snapshot = await setup(c)
    foundation = action(
        snapshot,
        "code.transfer_owner",
        "repository",
        c["refs"]["front", "repo_id"],
        "code-1",
        receiver_account_id="code-0" if change == "protected" else "code-2",
    )
    access = action(
        snapshot, "code.revoke_member", "membership", c["asset_ids"]["members"][1], "code-1"
    )

    class DeniedGateway(McpToolGateway):
        async def call(self, step, arguments, key):
            if change == "opa":
                self.settings = self.settings.model_copy(update={"opa_url": "http://127.0.0.1:1"})
            elif change == "receiver":
                reply = MockCorp(c["store"], c["store"].settings).execute(
                    c["tenant"],
                    "identity.disable_user",
                    {"user_id": c["asset_ids"]["users"][2]},
                    key="external-receiver-disabled",
                )
                assert reply.status == 200
            elif change == "revoked":
                directory = await c["client"].get("/v1/memory/organization", headers=auth("admin"))
                data = directory.json()
                for member in data["members"]:
                    if member["id"] == "finance":
                        member["active"] = False
                response = await c["client"].put(
                    "/v1/memory/organization",
                    headers=auth("admin"),
                    json={
                        "expected_version": data["version"],
                        "departments": data["departments"],
                        "members": data["members"],
                        "systems": data["systems"],
                    },
                )
                assert response.status_code == 200, response.text
            elif change in {"expired", "incomplete"}:
                # Explicit persisted evidence-corruption/expiry fault injection,
                # never a substitute for a successful business path.
                async with c["service"].connection() as conn:
                    if change == "expired":
                        await conn.execute(
                            "UPDATE approval_gates SET expires_at=now()-interval '1 second' "
                            "WHERE request_id=%s AND gate_id='foundation'",
                            (self.request_id,),
                        )
                    else:
                        await conn.execute(
                            "UPDATE asset_inventory_snapshots "
                            "SET result=jsonb_set(result,'{complete}','false') WHERE id=%s",
                            (snapshot["id"],),
                        )
            result = await super().call(step, arguments, key)
            assert result.status != "succeeded", result
            return result

    c["jobs"].gateway_factory = lambda settings, _: DeniedGateway(
        settings, "Bearer service", authorizer=CallAuthorizer("isolated-grant-secret")
    )
    row = await submit(c, [foundation, access])
    assert (await choose(c, row, "lead", "foundation")).status_code == 200
    await c["jobs"].run(row["id"])
    async with c["service"].connection() as conn:
        effects = await (
            await conn.execute(
                "SELECT * FROM mockcorp_asset_effects WHERE request_id=%s", (row["id"],)
            )
        ).fetchall()
        assert effects == []
    assert c["asset_ids"]["members"][1] in c["store"].snapshot(c["tenant"])["members"]
    if change == "revoked":
        for path in (
            f"/v1/assets/inventories/{snapshot['id']}",
            f"/v1/assets/operations/{row['id']}/effects",
            f"/v1/approval-requests/{row['id']}/events",
        ):
            assert (await c["client"].get(path, headers=auth("finance"))).status_code == 403


async def test_concurrent_mcp_owner_removals_preserve_owner_and_membership(assets):  # noqa: F811
    import asyncio

    from apps.mockcorp.service import MockCorp

    c = assets
    await setup(c)
    seeded = MockCorp(c["store"], c["store"].settings).execute(
        c["tenant"],
        "ticket.create_ticket",
        {
            "project_id": c["refs"]["front", "project_id"],
            "title": "Second independently approved handover",
            "assignee_id": c["asset_ids"]["users"][1],
        },
        key="seed-second-ticket",
    )
    assert seeded.status == 201
    response = await c["client"].post(
        "/v1/assets/inventories", headers=auth("finance"), json={"person_id": "emp", "page_size": 1}
    )
    assert response.status_code == 200 and response.json()["complete"]
    snapshot = response.json()
    rows = []
    for ticket_id in (c["asset_ids"]["tickets"][1], seeded.body["result"]["id"]):
        row = await submit(
            c,
            [
                action(
                    snapshot,
                    "ticket.transfer_assignee",
                    "ticket",
                    ticket_id,
                    "ticket-1",
                    receiver_account_id="ticket-2",
                ),
                action(
                    snapshot,
                    "code.revoke_member",
                    "membership",
                    c["asset_ids"]["members"][1],
                    "code-1",
                ),
            ],
        )
        assert (await choose(c, row, "lead", "foundation")).status_code == 200
        rows.append(row)
    await asyncio.gather(*(c["jobs"].run(row["id"]) for row in rows))
    for row in rows:
        assert (await choose(c, row, "security", "access")).status_code == 200
    await asyncio.gather(*(c["jobs"].run(row["id"]) for row in rows))
    assert c["asset_ids"]["members"][1] in c["store"].snapshot(c["tenant"])["members"]
    for row in rows:
        result = await c["client"].get(
            f"/v1/approval-requests/{row['id']}", headers=auth("finance")
        )
        assert result.json()["status"] == "blocked", result.text
        async with c["service"].connection() as conn:
            removed = await (
                await conn.execute(
                    "SELECT 1 FROM mockcorp_asset_effects "
                    "WHERE request_id=%s AND operation='code.revoke_member'",
                    (row["id"],),
                )
            ).fetchall()
            assert removed == []


async def test_real_worker_kill_after_mcp_commit_and_new_process_scan(assets, tmp_path):  # noqa: F811
    import asyncio
    import json
    import os
    import subprocess
    import sys

    c = assets
    snapshot = await setup(c)
    row = await submit(
        c,
        [
            action(
                snapshot,
                "code.transfer_owner",
                "repository",
                c["refs"]["front", "repo_id"],
                "code-1",
                receiver_account_id="code-2",
            ),
            action(
                snapshot, "code.revoke_member", "membership", c["asset_ids"]["members"][1], "code-1"
            ),
        ],
    )
    assert (await choose(c, row, "lead", "foundation")).status_code == 200
    settings = c["holder"][0]
    config = settings.model_dump(mode="json", exclude={"planning_providers"})
    for name in ("execution_encryption_key", "provider_grant_secret", "provider_service_identity"):
        config[name] = getattr(settings, name).get_secret_value()
    env = {
        **os.environ,
        "CASEFLOW_MCP_SETTINGS": json.dumps(config),
        "CASEFLOW_MCP_REQUEST_ID": row["id"],
    }
    marker = tmp_path / "mcp-committed.txt"
    process = await asyncio.to_thread(
        subprocess.Popen,
        [sys.executable, "-m", "tests.mcp_worker_process", "crash", str(marker)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        for _ in range(1000):
            if marker.is_file():
                break
            if process.poll() is not None:
                _, err = await asyncio.to_thread(process.communicate, timeout=5)
                pytest.fail("worker exited before commit: " + err.decode(errors="replace")[-1500:])
            await asyncio.sleep(0.05)
        else:
            pytest.fail("worker never reached MCP commit")
        process.kill()
        await asyncio.to_thread(process.communicate, timeout=10)
        assert process.returncode != 0
    finally:
        if process.poll() is None:
            process.kill()
            await asyncio.to_thread(process.communicate, timeout=10)
    async with c["service"].connection() as conn:
        before = await (
            await conn.execute(
                "SELECT credential,issued_at,expires_at FROM approval_gates "
                "WHERE request_id=%s AND gate_id='foundation'",
                (row["id"],),
            )
        ).fetchone()
    restarted = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "tests.mcp_worker_process", "drain", str(marker)],
        env=env,
        capture_output=True,
        timeout=60,
    )
    assert restarted.returncode == 0, restarted.stderr.decode(errors="replace")[-1500:]
    async with c["service"].connection() as conn:
        after = await (
            await conn.execute(
                "SELECT credential,issued_at,expires_at FROM approval_gates "
                "WHERE request_id=%s AND gate_id='foundation'",
                (row["id"],),
            )
        ).fetchone()
        assert before == after
        effects = await (
            await conn.execute(
                "SELECT operation FROM mockcorp_asset_effects WHERE request_id=%s", (row["id"],)
            )
        ).fetchall()
        assert [e["operation"] for e in effects] == ["code.transfer_owner"]
    current = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("finance"))
    assert current.json()["current_gate"] == "access", current.text
    assert current.json()["execution"]["steps"][0]["attempts"] == 1


@pytest.mark.parametrize("change", ["external", "capacity", "revoked"])
async def test_restore_does_not_overwrite_new_state_or_exceed_capacity(assets, change):  # noqa: F811
    from apps.mockcorp.service import MockCorp

    c = assets
    initial = await setup(c)
    row = await submit(
        c,
        [
            action(
                initial,
                "ticket.transfer_assignee",
                "ticket",
                c["asset_ids"]["tickets"][1],
                "ticket-1",
                receiver_account_id="ticket-2",
            ),
            action(
                initial, "money.unbind_seat", "user_binding", c["asset_ids"]["seats"][1], "money-1"
            ),
        ],
    )
    await finish(c, row, "plain_finance")
    effects = await c["client"].get(
        f"/v1/assets/operations/{row['id']}/effects", headers=auth("finance")
    )
    effect = next(e for e in effects.json()["items"] if e["system"] == "money")
    response = await c["client"].post(
        "/v1/assets/inventories", headers=auth("finance"), json={"person_id": "emp", "page_size": 1}
    )
    snapshot = response.json()
    restore = dict(
        operation="money.restore_asset",
        arguments={
            "snapshot_id": snapshot["id"],
            "person_id": "emp",
            "resource_id": effect["resource_id"],
            "expected_version": effect["after_version"],
            "source_account_id": "money-1",
            "source_key": effect["receipt_key"],
            "source_request_id": row["id"],
        },
    )
    request = await submit(
        c,
        [
            action(
                snapshot,
                "code.transfer_owner",
                "repository",
                c["refs"]["front", "repo_id"],
                "code-1",
                receiver_account_id="code-2",
            ),
            restore,
        ],
    )
    assert (await choose(c, request, "lead", "foundation")).status_code == 200
    await c["jobs"].run(request["id"])
    assert (await choose(c, request, "plain_finance", "access")).status_code == 200
    provider = MockCorp(c["store"], c["store"].settings)
    if change == "capacity":
        order = c["asset_ids"]["orders"][1]
        for i in (0, 1, 2):
            user = provider.execute(
                c["tenant"],
                "identity.create_user",
                {"username": "capacity_receiver_" + str(i), "display_name": "Capacity receiver"},
                key="external-capacity-user-" + str(i),
            )
            assert user.status == 201, user.body
            result = provider.execute(
                c["tenant"],
                "money.bind_seat",
                {"order_id": order, "user_id": user.body["result"]["id"]},
                key="external-capacity-" + str(i),
            )
            assert result.status == 201, result.body
    elif change == "external":
        # Authorized prior effect is changed by a separate supplier operation.
        provider.execute(
            c["tenant"],
            "money.refund",
            {"order_id": c["asset_ids"]["orders"][1], "amount_cents": 300},
            key="external-refund",
        )
    else:
        settings = c["holder"][0]
        c["holder"][0] = settings.model_copy(
            update={
                "auth_credentials": [
                    i.model_copy(update={"active": False}) if i.user_id == "plain_finance" else i
                    for i in settings.auth_credentials
                ]
            }
        )
    before = c["store"].snapshot(c["tenant"])
    await c["jobs"].run(request["id"])
    after = c["store"].snapshot(c["tenant"])
    assert before == after
    state = await c["client"].get(f"/v1/approval-requests/{request['id']}", headers=auth("finance"))
    assert state.json()["status"] == "blocked", state.text
    async with c["service"].connection() as conn:
        writes = await (
            await conn.execute(
                "SELECT 1 FROM mockcorp_asset_effects "
                "WHERE request_id=%s AND operation='money.restore_asset'",
                (request["id"],),
            )
        ).fetchall()
        assert writes == []


async def test_mcp_profile_actual_api_inventory_and_preview(assets):  # noqa: F811
    from apps.api.assets import get_inventory_service
    from apps.api.main import get_preview_client

    from tests.test_stage_workflow_integration import auto_body

    c = assets
    await setup(c)
    c["api"].dependency_overrides.pop(get_inventory_service)
    c["api"].dependency_overrides.pop(get_preview_client)
    state = c["store"].snapshot(c["tenant"])
    snapshot = await c["client"].post(
        "/v1/assets/inventories",
        headers=auth("finance"),
        json={"person_id": "emp", "page_size": 100},
    )
    assert snapshot.status_code == 200, snapshot.text
    assert snapshot.json()["complete"], snapshot.text
    await auto_body(c)
    assert c["store"].snapshot(c["tenant"]) == state
