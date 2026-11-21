"""Real MCP conditional writes after an external supplier edit, including ABA."""

from copy import deepcopy
from uuid import uuid4

import pytest
from apps.mockcorp.domain import Changes
from apps.mockcorp.store import LogEntry, Outcome, Reply
from core.tools.grant import CallAuthorizer
from core.tools.mcp_gateway import McpToolGateway

from tests.test_asset_inventory_integration import assets, closed, opa_server  # noqa: F401
from tests.test_mcp_asset_integration import (
    action,
    checked_gateway,
    finish,
    seed_receiver,
    setup,
    submit,
)
from tests.test_p0_p1_http_closure import auth
from tests.test_stage_workflow_integration import choose

pytestmark = pytest.mark.integration


def external_edit(c, collection, rid, value):
    """Test-only external provider edit through its transactional store.

    This is failure injection, never evidence that an authorized asset action
    succeeded. It produces its own external receipt and advances real revisions.
    """
    key = "external-edit-" + uuid4().hex

    def apply(state, _receipt):
        changes = Changes(state)
        if value is None:
            before = state[collection].pop(rid)
            changes.diff.append(dict(collection=collection, id=rid, before=before, after=None))
        else:
            changes.put(collection, value)
        return Outcome(
            Reply(200, {"operation": "external.edit", "diff": changes.diff}),
            persist=True,
            fingerprint=key,
            log=LogEntry(),
        )

    assert c["store"].transact(c["tenant"], key, apply, operation="external.edit").status == 200


def selected_actions(c, snapshot, operation):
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
    access = {
        "code.revoke_member": ("membership", c["asset_ids"]["members"][1], "code-1", {}),
        "code.adjust_permission": (
            "membership",
            c["asset_ids"]["members"][1],
            "code-1",
            {"permission": "write"},
        ),
        "money.unbind_seat": ("user_binding", c["asset_ids"]["seats"][1], "money-1", {}),
        "money.rebind_seat": (
            "user_binding",
            c["asset_ids"]["seats"][1],
            "money-1",
            {"receiver_account_id": "money-free"},
        ),
        "identity.soft_disable": (
            "account",
            c["asset_ids"]["users"][1],
            c["asset_ids"]["users"][1],
            {},
        ),
    }
    if operation in {"code.transfer_owner", "ticket.transfer_assignee"}:
        kind, rid, source, extra = access["code.revoke_member"]
        return [
            owner if operation.startswith("code.") else ticket,
            action(snapshot, "code.revoke_member", kind, rid, source, **extra),
        ]
    kind, rid, source, extra = access[operation]
    return [
        owner if not operation.startswith("money.") else ticket,
        action(snapshot, operation, kind, rid, source, **extra),
    ]


@pytest.mark.parametrize(
    "operation",
    [
        "code.transfer_owner",
        "ticket.transfer_assignee",
        "code.revoke_member",
        "code.adjust_permission",
        "money.unbind_seat",
        "money.rebind_seat",
        "identity.soft_disable",
    ],
)
async def test_each_asset_action_rechecks_actual_resource_version(assets, operation):  # noqa: F811
    c = assets
    snapshot = await setup(c)
    if operation == "money.rebind_seat":
        await seed_receiver(c)
    actions = selected_actions(c, snapshot, operation)
    observed = []

    class ConflictGateway(McpToolGateway):
        async def call(self, step, arguments, key):
            if step.operation != operation:
                return await super().call(step, arguments, key)
            kind, rid = arguments["resource_id"].split(":", 1)
            collection, field, replacement = {
                "repository": ("repos", "name", "Externally renamed repository"),
                "ticket": ("tickets", "title", "Externally edited ticket"),
                "membership": ("members", "permission", "admin"),
                "user_binding": ("seats", "active", False),
                "account": ("users", "password_version", 100),
            }[kind]
            current = c["store"].snapshot(c["tenant"])[collection][rid]
            external_edit(c, collection, rid, {**current, field: replacement})
            before = c["store"].snapshot(c["tenant"])
            token = self.call_authorization(step, arguments, key)
            for dry_run in (True, False):
                reply = await self.protocol(
                    operation, arguments, token=token, key=key, dry_run=dry_run
                )
                assert reply.status_code == 409, reply.text
                assert reply.json()["error"]["code"] == "asset_version_conflict", reply.text
                assert c["store"].snapshot(c["tenant"]) == before
            with c["store"]._connect() as conn:
                assert not conn.execute(
                    "SELECT 1 FROM mockcorp_receipts WHERE tenant=%s AND key=%s",
                    (c["tenant"], key),
                ).fetchone()
            observed.append(operation)
            return await super().call(step, arguments, key)

    c["jobs"].gateway_factory = lambda settings, _: ConflictGateway(
        settings, "Bearer service", authorizer=CallAuthorizer("isolated-grant-secret")
    )
    row = await submit(c, actions)
    assert (await choose(c, row, "lead", "foundation")).status_code == 200
    await c["jobs"].run(row["id"])
    if operation not in {"code.transfer_owner", "ticket.transfer_assignee"}:
        signer = "plain_finance" if operation.startswith("money.") else "security"
        assert (await choose(c, row, signer, "access")).status_code == 200
        await c["jobs"].run(row["id"])
    final = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("finance"))
    assert final.json()["status"] == "blocked", final.text
    assert observed == [operation]


async def test_revoke_member_dry_run_and_same_key_replay(assets):  # noqa: F811
    c = assets
    snapshot = await setup(c)
    c["jobs"].gateway_factory = lambda settings, _: checked_gateway(c, settings)
    row = await submit(c, selected_actions(c, snapshot, "code.revoke_member"))
    await finish(c, row)
    assert c["asset_ids"]["members"][1] not in c["store"].snapshot(c["tenant"])["members"]


async def test_receiver_account_version_cannot_change_after_confirmation(assets):  # noqa: F811
    c = assets
    snapshot = await setup(c)
    row = await submit(c, selected_actions(c, snapshot, "code.revoke_member"))
    assert (await choose(c, row, "lead", "foundation")).status_code == 200
    with c["store"]._connect() as conn:
        identity, data, version = conn.execute(
            "SELECT identity_user_id,data,version FROM mockcorp_accounts "
            "WHERE tenant=%s AND system='code' AND external_id='code-2'",
            (c["tenant"],),
        ).fetchone()
    changed = await c["client"].put(
        "/v1/assets/accounts",
        headers=auth("security"),
        json={
            **data,
            "system": "code",
            "external_id": "code-2",
            "identity_user_id": identity,
            "department_id": "front",
            "expected_version": version,
        },
    )
    assert changed.status_code == 200, changed.text
    before = c["store"].snapshot(c["tenant"])
    await c["jobs"].run(row["id"])
    final = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("finance"))
    assert final.json()["status"] == "blocked", final.text
    key = final.json()["execution"]["steps"][0]["key"]
    with c["store"]._connect() as conn:
        assert conn.execute(
            "SELECT error_code FROM mockcorp_oplog WHERE tenant=%s AND idempotency_key=%s",
            (c["tenant"], key),
        ).fetchall() == [("asset_receiver_version_changed",)]
    assert c["store"].snapshot(c["tenant"]) == before


@pytest.mark.parametrize("system", ["code", "ticket", "money", "identity"])
async def test_each_restore_rejects_aba_supplier_revision(assets, system):  # noqa: F811
    c = assets
    snapshot = await setup(c)
    initial_op = {
        "code": "code.revoke_member",
        "ticket": "money.unbind_seat",
        "money": "money.unbind_seat",
        "identity": "identity.soft_disable",
    }[system]
    row = await submit(c, selected_actions(c, snapshot, initial_op))
    await finish(c, row, "plain_finance" if system in {"money", "ticket"} else "security")
    response = await c["client"].get(
        f"/v1/assets/operations/{row['id']}/effects", headers=auth("finance")
    )
    assert response.status_code == 200, response.text
    effect = next(
        e
        for e in response.json()["items"]
        if e["system"] == system and (system != "code" or e["operation"] == "code.revoke_member")
    )
    response = await c["client"].post(
        "/v1/assets/inventories", headers=auth("finance"), json={"person_id": "emp", "page_size": 1}
    )
    assert response.status_code == 200 and response.json()["complete"], response.text
    fresh = response.json()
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
    restore = dict(
        operation=system + ".restore_asset",
        arguments=dict(
            snapshot_id=fresh["id"],
            person_id="emp",
            resource_id=effect["resource_id"],
            expected_version=effect["after_version"],
            source_account_id=c["asset_ids"]["users"][1] if system == "identity" else system + "-1",
            source_key=effect["receipt_key"],
            source_request_id=row["id"],
        ),
    )
    request = await submit(c, [foundation, restore])
    assert (await choose(c, request, "lead", "foundation")).status_code == 200
    await c["jobs"].run(request["id"])
    signer = "plain_finance" if system == "money" else "security"
    assert (await choose(c, request, signer, "access")).status_code == 200
    changed = next(i for i in effect["changes"] if i["collection"] not in {"metadata", "accounts"})
    after = deepcopy(changed["after"])
    if after is None:
        different = deepcopy(changed["before"])
    else:
        different = {
            **after,
            "title" if system == "ticket" else "external_revision_marker": "edited",
        }
    external_edit(c, changed["collection"], changed["id"], different)
    external_edit(c, changed["collection"], changed["id"], after)
    before = c["store"].snapshot(c["tenant"])
    await c["jobs"].run(request["id"])
    assert c["store"].snapshot(c["tenant"]) == before
    final = await c["client"].get(f"/v1/approval-requests/{request['id']}", headers=auth("finance"))
    assert final.json()["status"] == "blocked", final.text
    key = final.json()["execution"]["steps"][1]["key"]
    with c["store"]._connect() as conn:
        assert conn.execute(
            "SELECT error_code FROM mockcorp_oplog WHERE tenant=%s AND idempotency_key=%s",
            (c["tenant"], key),
        ).fetchall() == [("asset_restore_external_change",)]
        assert not conn.execute(
            "SELECT 1 FROM mockcorp_asset_effects WHERE tenant=%s AND request_id=%s "
            "AND operation=%s",
            (c["tenant"], request["id"], system + ".restore_asset"),
        ).fetchone()


@pytest.mark.parametrize("transport", ["http", "mcp_stdio"])
async def test_legacy_saga_seat_compensation_remains_receipt_bound(closed, monkeypatch, transport):  # noqa: F811
    from tests.test_p0_p1_http_closure import decision, freeze_legacy_request

    c = closed
    row = await freeze_legacy_request(
        c,
        {
            "text": "为张三(zhangsan)准备入职环境。",
            "today": "2026-10-24",
            "facts": {
                "employees": [{"name": "张三", "username": "zhangsan"}],
                "quantity": 1,
                "department_id": "front",
                "role": "employee",
                "permission": "read",
                "repo_id": c["refs"]["front", "repo_id"],
                "project_id": c["refs"]["front", "project_id"],
                "email_domain": "example.com",
                "start_date": "2026-10-28",
                "end_date": "2026-12-31",
                "paid_item": "developer_seat",
                "unit_price_cents": 500,
            },
        },
    )
    assert row["status"] == "awaiting_approval", row
    original = c["provider"].post

    async def fail_last_step(url, **kwargs):
        if str(url).endswith("/v1/ticket/tickets"):
            kwargs["params"] = {"fault": "domain_policy"}
        return await original(url, **kwargs)

    monkeypatch.setattr(c["provider"], "post", fail_last_step)
    if transport == "mcp_stdio":
        from core.tools.gateway import ToolResult

        class FailingTicketGateway(McpToolGateway):
            async def call(self, step, arguments, key):
                if step.operation == "ticket.create_ticket":
                    return ToolResult("compensation_required", "domain_policy")
                return await super().call(step, arguments, key)

        c["jobs"].gateway_factory = lambda settings, _: FailingTicketGateway(
            settings, "Bearer service", authorizer=CallAuthorizer("isolated-grant-secret")
        )
    approved = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/decision", json=decision(row), headers=auth("finance")
    )
    assert approved.status_code == 200, approved.text
    balance = c["store"].snapshot(c["tenant"])["balance_cents"]
    response = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/execute", headers=auth("lead")
    )
    assert response.status_code == 200, response.text
    assert response.json()["summary"]["compensated"] == ["p1_invite", "p1_order", "p1_seat"]
    state = c["store"].snapshot(c["tenant"])
    assert len(state["seats"]) == 1 and not next(iter(state["seats"].values()))["active"]
    assert not state["members"] and not state["tickets"]
    assert len(state["refunds"]) == 1 and state["balance_cents"] == balance
    undos = [
        entry
        for entry in c["store"].oplog(c["tenant"], limit=500)["items"]
        if entry["operation"] == "saga.compensate"
    ]
    assert len(undos) == 3 and all(entry["actor"] == "service" for entry in undos)
