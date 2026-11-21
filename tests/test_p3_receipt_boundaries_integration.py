"""Correct expectations for the three reviewed P3 defects; real API/OPA/DB/MCP."""

import asyncio
import json
import os
import subprocess
import sys
from copy import deepcopy

import pytest
from apps.mockcorp.service import MockCorp
from core.tools.grant import CallAuthorizer
from core.tools.mcp_gateway import McpToolGateway

from tests.test_asset_inventory_integration import assets, closed, opa_server  # noqa: F401
from tests.test_mcp_asset_integration import action, finish, setup, submit
from tests.test_mcp_asset_versions_integration import external_edit, selected_actions
from tests.test_p0_p1_http_closure import auth
from tests.test_stage_workflow_integration import choose

pytestmark = pytest.mark.integration


async def fresh(c):
    response = await c["client"].post(
        "/v1/assets/inventories",
        headers=auth("finance"),
        json={"person_id": "emp", "page_size": 1},
    )
    assert response.status_code == 200 and response.json()["complete"], response.text
    return response.json()


async def update_account(c, system, external_id, **changes):
    with c["store"]._connect() as conn:
        data, version = conn.execute(
            "SELECT data,version FROM mockcorp_accounts WHERE tenant=%s AND system=%s "
            "AND external_id=%s",
            (c["tenant"], system, external_id),
        ).fetchone()
    return await c["client"].put(
        "/v1/assets/accounts",
        headers=auth("security"),
        json={**data, **changes, "expected_version": version},
    )


async def remap(c, system, external_id, old, new):
    with c["store"]._connect() as conn:
        versions = dict(
            conn.execute(
                "SELECT person_id,version FROM asset_account_links WHERE tenant=%s "
                "AND system=%s AND external_id=%s",
                (c["tenant"], system, external_id),
            ).fetchall()
        )
    for person, status in ((old, "retired"), (new, "confirmed")):
        response = await c["client"].put(
            "/v1/assets/mappings",
            headers=auth("security"),
            json=dict(
                system=system,
                external_id=external_id,
                person_id=person,
                status=status,
                expected_version=versions.get(person, 0),
            ),
        )
        assert response.status_code == 200, response.text


def writes(c):
    with c["store"]._connect() as conn:
        return conn.execute(
            "SELECT key,response FROM mockcorp_receipts WHERE tenant=%s ORDER BY key",
            (c["tenant"],),
        ).fetchall()


async def recovery(c, system):
    snapshot = await setup(c)
    op = {"code": "code.revoke_member", "identity": "identity.soft_disable"}.get(
        system, "money.unbind_seat"
    )
    original = await submit(c, selected_actions(c, snapshot, op))
    await finish(c, original, "plain_finance" if system in {"money", "ticket"} else "security")
    response = await c["client"].get(
        f"/v1/assets/operations/{original['id']}/effects", headers=auth("finance")
    )
    assert response.status_code == 200, response.text
    effect = next(
        e
        for e in response.json()["items"]
        if e["system"] == system and (system != "code" or e["operation"] == "code.revoke_member")
    )
    snapshot = await fresh(c)
    foundation = (
        action(
            snapshot,
            "code.transfer_owner",
            "repository",
            c["refs"]["front", "repo_id"],
            "code-1",
            receiver_account_id="code-2",
        )
        if system in {"ticket", "money"}
        else action(
            snapshot,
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
            snapshot_id=snapshot["id"],
            person_id="emp",
            resource_id=effect["resource_id"],
            expected_version=effect["after_version"],
            source_key=effect["receipt_key"],
            source_request_id=original["id"],
            source_account_id=c["asset_ids"]["users"][1] if system == "identity" else system + "-1",
        ),
    )
    return foundation, restore


@pytest.mark.parametrize("system", ["code", "ticket", "money", "identity"])
async def test_restore_cannot_substitute_accounts_or_ignore_current_protection(assets, system):  # noqa: F811
    c = assets
    foundation, restore = await recovery(c, system)
    alternate = c["asset_ids"]["users"][2] if system == "identity" else system + "-2"
    protected = await update_account(
        c, system, restore["arguments"]["source_account_id"], protected=True, receive_eligible=False
    )
    assert protected.status_code == 200, protected.text
    snapshot = await fresh(c)
    foundation["arguments"]["snapshot_id"] = snapshot["id"]
    restore["arguments"]["snapshot_id"] = snapshot["id"]
    # Another person's account, then a normal second account of the same person.
    for same_person in (False, True):
        if same_person:
            reply = MockCorp(c["store"], c["store"].settings).execute(
                c["tenant"],
                "identity.create_user",
                {"username": "restore_alternative", "display_name": "Alternate"},
                key="seed-restore-alternative",
                actor="seed:isolated-test",
            )
            assert reply.status == 201, reply.body
            uid = reply.body["result"]["id"]
            alternate = uid if system == "identity" else system + "-alternative"
            response = await c["client"].put(
                "/v1/assets/accounts",
                headers=auth("security"),
                json=dict(
                    system=system,
                    external_id=alternate,
                    identity_user_id=uid,
                    department_id="front",
                    kind="personnel",
                    protected=False,
                    receive_eligible=True,
                    sessions_complete=True,
                    expected_version=0,
                ),
            )
            assert response.status_code == 200, response.text
            response = await c["client"].put(
                "/v1/assets/mappings",
                headers=auth("security"),
                json=dict(
                    system=system,
                    external_id=alternate,
                    person_id="emp",
                    expected_version=0,
                ),
            )
            assert response.status_code == 200, response.text
            snapshot = await fresh(c)
            foundation["arguments"]["snapshot_id"] = snapshot["id"]
            restore["arguments"]["snapshot_id"] = snapshot["id"]
        before, receipts = c["store"].snapshot(c["tenant"]), writes(c)
        wrong = deepcopy(restore)
        wrong["arguments"]["source_account_id"] = alternate
        response = await c["client"].post(
            "/v1/assets/operations/preview",
            headers=auth("finance"),
            json={"actions": [foundation, wrong]},
        )
        assert (
            response.status_code == 409
            and response.json()["detail"] == "asset_restore_source_mismatch"
        ), response.text
        after = c["store"].snapshot(c["tenant"])
        collection = {
            "code": "members",
            "ticket": "tickets",
            "money": "seats",
            "identity": "users",
        }[system]
        assert after[collection] == before[collection] and writes(c) == receipts
    # The account's external ID cannot be rebound to another Identity either.
    if system != "identity":
        rebound = await update_account(
            c,
            system,
            restore["arguments"]["source_account_id"],
            identity_user_id=c["asset_ids"]["users"][0],
        )
        assert rebound.status_code == 409, rebound.text
    qualified = await update_account(
        c, system, restore["arguments"]["source_account_id"], protected=False, receive_eligible=True
    )
    assert qualified.status_code == 200, qualified.text
    snapshot = await fresh(c)
    foundation["arguments"]["snapshot_id"] = snapshot["id"]
    restore["arguments"]["snapshot_id"] = snapshot["id"]
    request = await submit(c, [foundation, restore])
    assert (await choose(c, request, "lead", "foundation")).status_code == 200
    await c["jobs"].run(request["id"])
    assert (
        await choose(c, request, "plain_finance" if system == "money" else "security", "access")
    ).status_code == 200
    changed = await update_account(
        c, system, restore["arguments"]["source_account_id"], protected=True, receive_eligible=False
    )
    assert changed.status_code == 200, changed.text
    before, receipts = c["store"].snapshot(c["tenant"]), writes(c)
    await c["jobs"].run(request["id"])
    assert c["store"].snapshot(c["tenant"]) == before and writes(c) == receipts
    final = await c["client"].get(f"/v1/approval-requests/{request['id']}", headers=auth("finance"))
    assert final.json()["status"] == "blocked", final.text
    with c["store"]._connect() as conn:
        assert not conn.execute(
            "SELECT 1 FROM mockcorp_asset_effects WHERE tenant=%s AND request_id=%s "
            "AND operation=%s",
            (c["tenant"], request["id"], system + ".restore_asset"),
        ).fetchone()
    # Even the original external ID is insufficient after its person mapping changes.
    changed = await update_account(
        c, system, restore["arguments"]["source_account_id"], protected=False, receive_eligible=True
    )
    assert changed.status_code == 200, changed.text
    await remap(c, system, restore["arguments"]["source_account_id"], "emp", "peer")
    snapshot = await fresh(c)
    restore["arguments"]["snapshot_id"] = snapshot["id"]
    foundation["arguments"]["snapshot_id"] = snapshot["id"]
    response = await c["client"].post(
        "/v1/assets/operations/preview",
        headers=auth("finance"),
        json={"actions": [restore, foundation]},
    )
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == "asset_restore_account_binding_changed", response.text
    assert writes(c) == receipts


async def test_registry_cannot_replace_effective_owner_or_claim_revocation(assets):  # noqa: F811
    c = assets
    await setup(c)
    before, receipts = c["store"].snapshot(c["tenant"]), writes(c)
    with c["store"]._connect() as conn:
        owners = conn.execute(
            "SELECT data,version FROM mockcorp_asset_metadata WHERE tenant=%s AND system='code'",
            (c["tenant"],),
        ).fetchall()
    for target in ("code-2", "code-0", "nonmember", "missing"):
        response = await c["client"].put(
            "/v1/assets/metadata",
            headers=auth("security"),
            json=dict(
                system="code",
                resource_id=c["refs"]["front", "repo_id"],
                department_id="front",
                expected_version=1,
                facts=dict(owner_account_ids=[target], ownership_complete=True),
            ),
        )
        assert (
            response.status_code == 409
            and response.json()["detail"] == "asset_owner_change_requires_approved_operation"
        ), response.text
    response = await update_account(
        c,
        "identity",
        c["asset_ids"]["users"][1],
        sessions=[{"id": "supported-session", "status": "revoked"}],
    )
    assert response.status_code == 409, response.text
    response = await c["client"].put(
        "/v1/assets/metadata",
        headers=auth("security"),
        json=dict(
            system="money",
            resource_id=c["asset_ids"]["orders"][1],
            department_id="front",
            expected_version=1,
            facts=dict(
                currency="CNY",
                cost_department_id="front",
                subscription_status="cancelled",
                renewal="disabled",
            ),
        ),
    )
    assert response.status_code == 409, response.text
    with c["store"]._connect() as conn:
        assert (
            conn.execute(
                "SELECT data,version FROM mockcorp_asset_metadata "
                "WHERE tenant=%s AND system='code'",
                (c["tenant"],),
            ).fetchall()
            == owners
        )
        assert not conn.execute(
            "SELECT 1 FROM approval_requests WHERE tenant=%s", (c["tenant"],)
        ).fetchone()
    assert c["store"].snapshot(c["tenant"]) == before and writes(c) == receipts


async def two_accounts(c):
    await setup(c)
    reply = MockCorp(c["store"], c["store"].settings).execute(
        c["tenant"],
        "identity.create_user",
        {"username": "second_account", "display_name": "Second"},
        key="seed-second-identity",
        actor="seed:isolated-test",
    )
    assert reply.status == 201, reply.body
    extra = reply.body["result"]["id"]
    response = await c["client"].put(
        "/v1/assets/accounts",
        headers=auth("security"),
        json=dict(
            system="identity",
            external_id=extra,
            identity_user_id=extra,
            department_id="front",
            kind="personnel",
            protected=False,
            receive_eligible=True,
            sessions_complete=True,
            sessions=[{"id": "second-session", "status": "active"}],
            expected_version=0,
        ),
    )
    assert response.status_code == 200, response.text
    response = await c["client"].put(
        "/v1/assets/mappings",
        headers=auth("security"),
        json=dict(
            system="identity",
            external_id=extra,
            person_id="emp",
            expected_version=0,
        ),
    )
    assert response.status_code == 200, response.text
    first = c["asset_ids"]["users"][1]
    snapshot = await fresh(c)
    actions = [
        action(
            snapshot,
            "code.transfer_owner",
            "repository",
            c["refs"]["front", "repo_id"],
            "code-1",
            receiver_account_id="code-2",
        ),
        action(snapshot, "identity.soft_disable", "account", first, first),
        action(snapshot, "identity.soft_disable", "account", extra, extra),
    ]
    row = await submit(c, actions)
    assert (await choose(c, row, "lead", "foundation")).status_code == 200
    await c["jobs"].run(row["id"])
    assert (await choose(c, row, "security", "access")).status_code == 200
    return row, first, extra, actions


@pytest.mark.parametrize("assets", [{"owners": None}], indirect=True)
async def test_owner_initialization_checks_real_membership_and_receiver(assets):  # noqa: F811
    c = assets
    member_id = c["asset_ids"]["members"][2]
    external_edit(c, "members", member_id, None)
    before, receipts = c["store"].snapshot(c["tenant"]), writes(c)
    for target, error in (
        ("code-0", "asset_account_protected_or_unqualified"),
        ("missing", "asset_account_protected_or_unqualified"),
        ("code-2", "asset_receiver_membership_required"),
    ):
        response = await c["client"].put(
            "/v1/assets/metadata",
            headers=auth("security"),
            json=dict(
                system="code",
                resource_id=c["refs"]["front", "repo_id"],
                department_id="front",
                expected_version=0,
                facts=dict(owner_account_ids=[target], ownership_complete=True),
            ),
        )
        assert response.status_code in {403, 409} and response.json()["detail"] == error, (
            response.text
        )
    response = await c["client"].put(
        "/v1/assets/metadata",
        headers=auth("security"),
        json=dict(
            system="code",
            resource_id=c["refs"]["front", "repo_id"],
            department_id="front",
            expected_version=0,
            facts=dict(owner_account_ids=["code-1"], ownership_complete=True),
        ),
    )
    assert response.status_code == 200, response.text
    assert c["store"].snapshot(c["tenant"]) == before and writes(c) == receipts


async def test_unsupported_repeated_or_mixed_snapshot_plan_rejected_before_writes(assets):  # noqa: F811
    c = assets
    snapshot = await setup(c)
    actions = selected_actions(c, snapshot, "code.revoke_member")
    before, receipts = c["store"].snapshot(c["tenant"]), writes(c)
    repeated = await c["client"].post(
        "/v1/assets/operations/preview",
        headers=auth("finance"),
        json={"actions": [*actions, actions[1]]},
    )
    assert (
        repeated.status_code == 409
        and repeated.json()["detail"] == "asset_repeated_resource_requires_new_plan"
    ), repeated.text
    snapshot = await fresh(c)
    actions[1]["arguments"]["snapshot_id"] = snapshot["id"]
    mixed = await c["client"].post(
        "/v1/assets/operations/preview",
        headers=auth("finance"),
        json={"actions": actions},
    )
    assert (
        mixed.status_code == 409
        and mixed.json()["detail"] == "asset_workflow_single_snapshot_required"
    ), mixed.text
    assert c["store"].snapshot(c["tenant"]) == before and writes(c) == receipts


def assert_disables(c, row, first, extra, count):
    state = c["store"].snapshot(c["tenant"])
    assert state["users"][first]["active"] is False
    assert state["users"][extra]["active"] is (count == 1)
    with c["store"]._connect() as conn:
        effects = conn.execute(
            "SELECT e.receipt_key,e.resource_id,e.object_bindings,r.response "
            "FROM mockcorp_asset_effects e "
            "JOIN mockcorp_receipts r ON r.tenant=e.tenant AND r.key=e.receipt_key "
            "WHERE e.tenant=%s AND e.request_id=%s AND e.operation='identity.soft_disable'",
            (c["tenant"], row["id"]),
        ).fetchall()
        assert len(effects) == count and len({e[0] for e in effects}) == count
        assert {e[1] for e in effects} == {"account:" + uid for uid in (first, extra)[:count]}
        assert all(e[2] == e[3]["object_bindings"] and e[3]["dry_run"] is False for e in effects)
        events = conn.execute(
            "SELECT step_id FROM workflow_events WHERE tenant=%s AND request_id=%s "
            "AND step_id IS NOT NULL AND status='succeeded'",
            (c["tenant"], row["id"]),
        ).fetchall()
        assert len(events) == count + 1


async def test_identity_restore_combination_requires_new_plan_before_first_write(assets):  # noqa: F811
    c = assets
    foundation, restore = await recovery(c, "identity")
    snapshot = await fresh(c)
    foundation["arguments"]["snapshot_id"] = snapshot["id"]
    restore["arguments"]["snapshot_id"] = snapshot["id"]
    adjustment = action(
        snapshot,
        "code.adjust_permission",
        "membership",
        c["asset_ids"]["members"][1],
        "code-1",
        permission="write",
    )
    before, receipts = c["store"].snapshot(c["tenant"]), writes(c)
    response = await c["client"].post(
        "/v1/assets/operations/preview",
        headers=auth("finance"),
        json={"actions": [foundation, restore, adjustment]},
    )
    assert (
        response.status_code == 409
        and response.json()["detail"] == "asset_identity_restore_requires_separate_plan"
    ), response.text
    assert c["store"].snapshot(c["tenant"]) == before and writes(c) == receipts


@pytest.mark.parametrize("response_loss", [False, True])
async def test_same_request_disables_two_independent_accounts(assets, response_loss):  # noqa: F811
    c = assets
    row, first, extra, _ = await two_accounts(c)
    if response_loss:

        class LostReply(McpToolGateway):
            async def call(self, step, arguments, key):
                self.exit_after_commit = step.id == "asset_1"
                result = await super().call(step, arguments, key)
                if self.exit_after_commit:
                    assert result.outcome_unknown
                return result

        c["jobs"].gateway_factory = lambda settings, _: LostReply(
            settings, "Bearer service", authorizer=CallAuthorizer("isolated-grant-secret")
        )
    await c["jobs"].run(row["id"])
    assert_disables(c, row, first, extra, 2)
    final = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("finance"))
    assert final.json()["status"] == "succeeded", final.text
    assert all(s["attempts"] == 1 for s in final.json()["execution"]["steps"])


@pytest.mark.parametrize("change", ["version", "protection", "mapping", "authority"])
async def test_own_effect_does_not_hide_external_changes(assets, change):  # noqa: F811
    c = assets
    row, first, extra, _ = await two_accounts(c)

    class ChangeAfterFirst(McpToolGateway):
        async def call(self, step, arguments, key):
            result = await super().call(step, arguments, key)
            if step.id == "asset_1":
                assert result.status == "succeeded"
                if change == "version":
                    user = c["store"].snapshot(c["tenant"])["users"][extra]
                    external_edit(c, "users", extra, {**user, "password_version": 100})
                elif change == "protection":
                    response = await update_account(c, "identity", extra, protected=True)
                    assert response.status_code == 200, response.text
                elif change == "mapping":
                    await remap(c, "identity", extra, "emp", "peer")
                else:
                    settings = c["holder"][0]
                    c["holder"][0] = settings.model_copy(
                        update={
                            "auth_credentials": [
                                i.model_copy(
                                    update={"roles": [r for r in i.roles if r != "security_admin"]}
                                )
                                if i.user_id == "finance"
                                else i
                                for i in settings.auth_credentials
                            ]
                        }
                    )
            return result

    c["jobs"].gateway_factory = lambda settings, _: ChangeAfterFirst(
        settings, "Bearer service", authorizer=CallAuthorizer("isolated-grant-secret")
    )
    await c["jobs"].run(row["id"])
    assert_disables(c, row, first, extra, 1)
    final = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("lead"))
    assert final.json()["status"] == "blocked", final.text


async def test_two_account_restart_after_first_committed_effect(assets, tmp_path):  # noqa: F811
    c = assets
    row, first, extra, _ = await two_accounts(c)
    settings = c["holder"][0]
    config = settings.model_dump(mode="json", exclude={"planning_providers"})
    for name in ("execution_encryption_key", "provider_grant_secret", "provider_service_identity"):
        config[name] = getattr(settings, name).get_secret_value()
    env = {
        **os.environ,
        "CASEFLOW_MCP_SETTINGS": json.dumps(config),
        "CASEFLOW_MCP_REQUEST_ID": row["id"],
        "CASEFLOW_MCP_PAUSE_OPERATION": "identity.soft_disable",
    }
    marker = tmp_path / "first-disable.txt"
    with c["store"]._connect() as conn:
        before = conn.execute(
            "SELECT credential,issued_at,expires_at FROM approval_gates WHERE request_id=%s "
            "AND gate_id='access'",
            (row["id"],),
        ).fetchone()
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
                pytest.fail(err.decode(errors="replace")[-1500:])
            await asyncio.sleep(0.05)
        else:
            pytest.fail("worker never committed first disable")
        process.kill()
        await asyncio.to_thread(process.communicate, timeout=10)
        assert process.returncode != 0
    finally:
        if process.poll() is None:
            process.kill()
            await asyncio.to_thread(process.communicate, timeout=10)
    state = c["store"].snapshot(c["tenant"])
    assert not state["users"][first]["active"] and state["users"][extra]["active"]
    restarted = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "tests.mcp_worker_process", "drain", str(marker)],
        env=env,
        capture_output=True,
        timeout=90,
    )
    assert restarted.returncode == 0, restarted.stderr.decode(errors="replace")[-1500:]
    assert_disables(c, row, first, extra, 2)
    with c["store"]._connect() as conn:
        assert (
            conn.execute(
                "SELECT credential,issued_at,expires_at FROM approval_gates WHERE request_id=%s "
                "AND gate_id='access'",
                (row["id"],),
            ).fetchone()
            == before
        )
    final = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("finance"))
    assert final.json()["status"] == "succeeded", final.text
    assert all(s["attempts"] == 1 for s in final.json()["execution"]["steps"])
