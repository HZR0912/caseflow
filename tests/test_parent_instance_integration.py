"""Parent identity and execution boundaries: actual API/OPA/PG/MCP provider.

External state edits are failure injection, never claimed as normal API writes.
Barriers exist exclusively in tests; production has no test credential or hook.
"""

import asyncio
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from copy import deepcopy

import pytest
from core.assets import workflow
from core.assets.evidence import restoration_digest
from core.tools import mcp_gateway
from core.tools.preview_auth import digest

from tests.test_asset_inventory_integration import assets, closed, opa_server  # noqa: F401
from tests.test_mcp_asset_integration import action, choose, finish, setup, submit
from tests.test_mcp_asset_versions_integration import external_edit
from tests.test_p0_p1_http_closure import auth
from tests.test_p3_receipt_boundaries_integration import fresh, recovery
from tests.test_preview_authorization_integration import edit_org

pytestmark = pytest.mark.integration
PATHS = ["member", "owner", "ticket", "money"]


async def source(c, path):
    if path != "owner":
        return await recovery(c, {"member": "code"}.get(path, path))
    snapshot = await setup(c)
    repo = c["refs"]["front", "repo_id"]
    original = await submit(
        c,
        [
            action(
                snapshot,
                "code.transfer_owner",
                "repository",
                repo,
                "code-1",
                receiver_account_id="code-2",
            ),
            action(
                snapshot,
                "code.adjust_permission",
                "membership",
                c["asset_ids"]["members"][1],
                "code-1",
                permission="write",
            ),
        ],
    )
    await finish(c, original)
    with c["store"]._connect() as conn:
        key, version = conn.execute(
            "SELECT receipt_key,after_version FROM mockcorp_asset_effects WHERE "
            "request_id=%s AND operation='code.transfer_owner'",
            (original["id"],),
        ).fetchone()
    snapshot = await fresh(c)
    return (
        action(
            snapshot,
            "ticket.transfer_assignee",
            "ticket",
            c["asset_ids"]["tickets"][1],
            "ticket-1",
            receiver_account_id="ticket-2",
        ),
        dict(
            operation="code.restore_asset",
            arguments=dict(
                snapshot_id=snapshot["id"],
                person_id="emp",
                resource_id="repository:" + repo,
                expected_version=version,
                source_key=key,
                source_request_id=original["id"],
                source_account_id="code-1",
            ),
        ),
    )


def parent(c, path):
    if path in {"owner", "member"}:
        return "repos", c["refs"]["front", "repo_id"]
    if path == "ticket":
        return "projects", c["refs"]["front", "project_id"]
    return "orders", c["asset_ids"]["orders"][1]


async def move(c, path):
    collection, rid = parent(c, path)
    if path == "money":
        # Failure injection: external provider classification change. Registry
        # correctly rejects department changes; no production bypass is added.
        with c["store"]._connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,24))", (c["tenant"],))
            conn.execute(
                "UPDATE mockcorp_asset_metadata SET "
                "department_id='back',version=version+1 WHERE tenant=%s AND "
                "system='money' AND resource_id=%s",
                (c["tenant"], rid),
            )
        return
    kind = "repo_id" if collection == "repos" else "project_id"

    def transform(org):
        for item in org["systems"]:
            if item["kind"] == kind:
                if item["resource_id"] == rid:
                    item.update(department_id="back", owner_id="other")
                elif item["department_id"] == "back":
                    item.update(department_id="front", owner_id="lead")

    await edit_org(c, transform)


async def prepare_access(c, actions):
    row = await submit(c, actions)
    response = await choose(c, row, "lead", "foundation")
    assert response.status_code == 200, response.text
    await c["jobs"].run(row["id"])
    return row


async def assert_no_restore(c, row, operation, before):
    assert c["store"].snapshot(c["tenant"]) == before
    with c["store"]._connect() as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM mockcorp_asset_effects WHERE request_id=%s AND operation=%s",
                (row["id"], operation),
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT count(*) FROM mockcorp_receipts WHERE tenant=%s AND "
                "response->>'operation'=%s AND key IN (SELECT value->>'key' FROM "
                "execution_runs e,jsonb_array_elements(e.journal->'steps') value "
                "WHERE e.request_id=%s)",
                (c["tenant"], operation, row["id"]),
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT count(*) FROM workflow_events WHERE request_id=%s AND "
                "step_id='asset_1' AND status='succeeded'",
                (row["id"],),
            ).fetchone()[0]
            == 0
        )


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("phase", ["prepare", "mint", "after_mint"])
async def test_current_scope_at_each_boundary(assets, path, phase):  # noqa: F811
    c = assets
    foundation, restore = await source(c, path)
    if phase == "prepare":
        await move(c, path)
        observed = await c["client"].post(
            "/v1/assets/inventories",
            headers=auth("finance"),
            json={"person_id": "emp", "page_size": 1},
        )
        assert observed.status_code == 200, observed.text
        snapshot = observed.json()
        for item in (foundation, restore):
            item["arguments"]["snapshot_id"] = snapshot["id"]
        before = c["store"].snapshot(c["tenant"])
        response = await c["client"].post(
            "/v1/assets/operations/preview",
            headers=auth("finance"),
            json={"actions": [foundation, restore]},
        )
        expected = (
            (403, "asset_restore_parent_out_of_scope")
            if snapshot["complete"]
            else (409, "asset_inventory_incomplete_or_target_changed")
        )
        assert (response.status_code, response.json()["detail"]) == expected, response.text
        assert c["store"].snapshot(c["tenant"]) == before
        return
    row = await prepare_access(c, [foundation, restore])
    if phase == "after_mint":
        response = await choose(
            c, row, "plain_finance" if path == "money" else "security", "access"
        )
        assert response.status_code == 200, response.text
        with c["store"]._connect() as conn:
            credential, decision = conn.execute(
                "SELECT credential,decision FROM approval_gates WHERE request_id=%s "
                "AND gate_id='access'",
                (row["id"],),
            ).fetchone()
            assert credential and decision["decision"] == "approve"
            assert (
                conn.execute(
                    "SELECT count(*) FROM mockcorp_asset_effects WHERE request_id=%s "
                    "AND operation=%s",
                    (row["id"], restore["operation"]),
                ).fetchone()[0]
                == 0
            )
    await move(c, path)
    before = c["store"].snapshot(c["tenant"])
    if phase == "mint":
        response = await choose(
            c, row, "plain_finance" if path == "money" else "security", "access"
        )
        assert response.status_code == 403, response.text
        assert response.json()["detail"] == "asset_restore_parent_out_of_scope"
        with c["store"]._connect() as conn:
            assert (
                conn.execute(
                    "SELECT credential FROM approval_gates WHERE request_id=%s AND "
                    "gate_id='access'",
                    (row["id"],),
                ).fetchone()[0]
                is None
            )
    else:
        await c["jobs"].run(row["id"])
        detail = await c["client"].get(
            f"/v1/approval-requests/{row['id']}", headers=auth("finance")
        )
        assert detail.json()["status"] == "blocked", detail.text
        assert detail.json()["waiting_reason"] == "asset_restore_parent_out_of_scope", detail.text
    await assert_no_restore(c, row, restore["operation"], before)


@pytest.mark.parametrize("path", PATHS)
async def test_same_instance_attribute_change_before_new_approval_is_valid(assets, path):  # noqa: F811
    c = assets
    foundation, restore = await source(c, path)
    collection, rid = parent(c, path)
    state = c["store"].snapshot(c["tenant"])
    value = deepcopy(state[collection][rid])
    # Explicit synthetic external ordinary property edit, not replacement.
    field = {"repos": "name", "projects": "name", "orders": "item"}[collection]
    value[field] += "-observed-change"
    external_edit(c, collection, rid, value)
    snapshot = await fresh(c)
    for item in (foundation, restore):
        item["arguments"]["snapshot_id"] = snapshot["id"]
    row = await submit(c, [foundation, restore])
    await finish(c, row, "plain_finance" if path == "money" else "security")
    with c["store"]._connect() as conn:
        effects = conn.execute(
            "SELECT e.parent_bindings,r.response,e.changes FROM "
            "mockcorp_asset_effects e JOIN mockcorp_receipts r ON r.tenant=e.tenant "
            "AND r.key=e.receipt_key WHERE e.request_id=%s AND e.operation=%s",
            (row["id"], restore["operation"]),
        ).fetchall()
        assert len(effects) == 1
        assert effects[0][0] == effects[0][1]["parent_bindings"]
        assert effects[0][0][0]["generation"] == 1
    actual = c["store"].snapshot(c["tenant"])
    for change in effects[0][2]:
        if change["collection"] not in {"metadata", "accounts"}:
            assert actual[change["collection"]].get(change["id"]) == change["after"]


@pytest.mark.parametrize(
    "fault", ["missing_history", "missing_version", "deleted_conflict", "replacement"]
)
async def test_parent_identity_requires_original_evidence(assets, fault):  # noqa: F811
    c = assets
    foundation, restore = await source(c, "member")
    collection, rid = parent(c, "member")
    if fault == "missing_history":
        # Pre-0017 effect fixture, including the older NULL account-binding shape.
        with c["store"]._connect() as conn:
            conn.execute(
                "UPDATE mockcorp_asset_effects SET "
                "parent_bindings=NULL,object_bindings=NULL WHERE tenant=%s AND receipt_key=%s",
                (c["tenant"], restore["arguments"]["source_key"]),
            )
            conn.execute(
                "UPDATE mockcorp_receipts SET "
                "response=response-'parent_bindings'-'object_bindings' WHERE tenant=%s AND key=%s",
                (c["tenant"], restore["arguments"]["source_key"]),
            )
        code = "asset_restore_parent_identity_unproven"
    elif fault in {"missing_version", "deleted_conflict"}:
        with c["store"]._connect() as conn:
            if fault == "missing_version":
                conn.execute(
                    "DELETE FROM mockcorp_resource_versions WHERE tenant=%s AND "
                    "collection=%s AND resource_id=%s",
                    (c["tenant"], collection, rid),
                )
            else:
                conn.execute(
                    "UPDATE mockcorp_resource_versions SET deleted=true WHERE "
                    "tenant=%s AND collection=%s AND resource_id=%s",
                    (c["tenant"], collection, rid),
                )
        code = "asset_restore_parent_version_unproven"
    else:
        old = c["store"].snapshot(c["tenant"])[collection][rid]
        external_edit(c, collection, rid, None)
        external_edit(c, collection, rid, old)
        with c["store"]._connect() as conn:
            assert (
                conn.execute(
                    "SELECT generation FROM mockcorp_resource_versions WHERE "
                    "tenant=%s AND collection=%s AND resource_id=%s",
                    (c["tenant"], collection, rid),
                ).fetchone()[0]
                == 2
            )
        code = "asset_restore_parent_instance_changed"
    before = c["store"].snapshot(c["tenant"])
    response = await c["client"].post(
        "/v1/assets/operations/preview",
        headers=auth("finance"),
        json={"actions": [foundation, restore]},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == code, response.text
    assert c["store"].snapshot(c["tenant"]) == before


async def wait_for(predicate):
    async with asyncio.timeout(12):
        while not predicate():  # noqa: ASYNC110 - cross-process/file or PostgreSQL barrier
            await asyncio.sleep(0.02)


def waiting_asset_lock(c):
    with c["store"]._connect() as conn:
        return (
            conn.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE "
                "datname=current_database() AND wait_event='advisory' AND query LIKE "
                "'%hashtextextended%' AND pid!=pg_backend_pid()"
            ).fetchone()[0]
            > 0
        )


@pytest.mark.parametrize("first", ["migration", "restore"])
async def test_actual_supplier_transaction_and_org_service_interleave(
    assets,  # noqa: F811
    monkeypatch,
    tmp_path,
    first,
):
    c = assets
    foundation, restore = await source(c, "member")
    row = await prepare_access(c, [foundation, restore])
    response = await choose(c, row, "security", "access")
    assert response.status_code == 200, response.text
    before = c["store"].snapshot(c["tenant"])
    root = tmp_path / "supplier"
    original_params = mcp_gateway.StdioServerParameters

    def params(**kwargs):
        kwargs["args"] = ["-m", "tests.mcp_scope_barrier"]
        kwargs["env"] = {
            **kwargs["env"],
            "CASEFLOW_TEST_SCOPE_BARRIER": str(root),
            "CASEFLOW_TEST_SCOPE_MODE": "before_transaction" if first == "migration" else "inside",
        }
        return original_params(**kwargs)

    monkeypatch.setattr(mcp_gateway, "StdioServerParameters", params)
    if first == "restore":
        writer = asyncio.create_task(c["jobs"].run(row["id"]))
        await wait_for(lambda: root.with_suffix(".reached").exists())
        mover = asyncio.create_task(move(c, "member"))
        try:
            await wait_for(lambda: waiting_asset_lock(c))
            assert not mover.done()
        finally:
            root.with_suffix(".release").write_text("continue")
        await asyncio.wait_for(asyncio.gather(writer, mover), 30)
        detail = await c["client"].get(
            f"/v1/approval-requests/{row['id']}", headers=auth("finance")
        )
        assert detail.json()["status"] == "succeeded", detail.text
        with c["store"]._connect() as conn:
            assert (
                conn.execute(
                    "SELECT count(*) FROM mockcorp_asset_effects WHERE request_id=%s "
                    "AND operation='code.restore_asset'",
                    (row["id"],),
                ).fetchone()[0]
                == 1
            )
    else:
        reached, release = asyncio.Event(), asyncio.Event()
        original_session = c["service"].session

        class Proxy:
            def __init__(self, conn):
                self.conn = conn

            def __getattr__(self, name):
                return getattr(self.conn, name)

            async def execute(self, query, params=None):
                result = await self.conn.execute(query, params)
                if query.startswith("UPDATE org_versions SET version=version+1"):
                    reached.set()
                    await asyncio.wait_for(release.wait(), 12)
                return result

        @asynccontextmanager
        async def session(key=None):
            async with original_session(key) as (conn, graph):
                yield (Proxy(conn) if key == "organization:" + c["tenant"] else conn), graph

        monkeypatch.setattr(c["service"], "session", session)
        writer = asyncio.create_task(c["jobs"].run(row["id"]))
        await wait_for(lambda: root.with_suffix(".reached").exists())
        mover = asyncio.create_task(move(c, "member"))
        await asyncio.wait_for(reached.wait(), 12)
        root.with_suffix(".release").write_text("enter supplier transaction")
        try:
            await wait_for(lambda: waiting_asset_lock(c))
            assert not writer.done()
        finally:
            release.set()
        await asyncio.wait_for(asyncio.gather(mover, writer), 30)
        detail = await c["client"].get(
            f"/v1/approval-requests/{row['id']}", headers=auth("finance")
        )
        assert detail.json()["status"] == "blocked", detail.text
        assert detail.json()["waiting_reason"] == "asset_restore_parent_out_of_scope", detail.text
        await assert_no_restore(c, row, restore["operation"], before)
    with c["store"]._connect() as conn:
        assert (
            conn.execute(
                "SELECT department_id FROM org_systems WHERE tenant=%s AND "
                "kind='repo_id' AND resource_id=%s",
                (c["tenant"], parent(c, "member")[1]),
            ).fetchone()[0]
            == "back"
        )


@pytest.mark.parametrize("shape", ["pre_scope", "four_fields"])
async def test_legacy_summary_without_parent_revision_requires_new_plan(
    assets,  # noqa: F811
    monkeypatch,
    shape,
):
    c = assets
    foundation, restore = await source(c, "member")

    # Test-only historical summary encoder; plan is normally submitted/signed
    # and never modified after freezing. Source has genuine parent evidence.
    def old_digest(effect):
        if shape == "pre_scope":
            return restoration_digest(effect, with_resource_scope=False)
        return digest(
            {k: effect[k] for k in ("after_version", "resource_id", "person_id", "system")}
        )

    monkeypatch.setattr(workflow, "restoration_digest", old_digest)
    row = await prepare_access(c, [foundation, restore])
    before = c["store"].snapshot(c["tenant"])
    response = await choose(c, row, "security", "access")
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "asset_restore_frozen_parent_version_unproven"
    with c["store"]._connect() as conn:
        assert conn.execute(
            "SELECT decision,credential FROM approval_gates WHERE request_id=%s "
            "AND gate_id='access'",
            (row["id"],),
        ).fetchone() == (None, None)
    await assert_no_restore(c, row, restore["operation"], before)


@pytest.mark.parametrize("changed", [False, True])
async def test_old_scoped_digest_still_binds_parent_revision(assets, monkeypatch, changed):  # noqa: F811
    c = assets
    foundation, restore = await source(c, "member")

    def scoped_digest(effect):
        prior_scope = []
        for item in effect["resource_scope"]:
            prior = {k: v for k, v in item.items() if k not in {"generation", "digest"}}
            prior["digest"] = digest(prior)
            prior_scope.append(prior)
        return restoration_digest({**effect, "resource_scope": prior_scope})

    monkeypatch.setattr(workflow, "restoration_digest", scoped_digest)
    row = await prepare_access(c, [foundation, restore])
    collection, rid = parent(c, "member")
    if changed:
        value = deepcopy(c["store"].snapshot(c["tenant"])[collection][rid])
        value["name"] += "-after-freeze"
        external_edit(c, collection, rid, value)
    before = c["store"].snapshot(c["tenant"])
    response = await choose(c, row, "security", "access")
    if changed:
        assert response.status_code == 403, response.text
        assert response.json()["detail"] == "provider_asset_restore_binding_mismatch"
        await assert_no_restore(c, row, restore["operation"], before)
    else:
        assert response.status_code == 200, response.text
        await c["jobs"].run(row["id"])
        detail = await c["client"].get(
            f"/v1/approval-requests/{row['id']}", headers=auth("finance")
        )
        assert detail.json()["status"] == "succeeded", detail.text
        with c["store"]._connect() as conn:
            assert (
                conn.execute(
                    "SELECT count(*) FROM mockcorp_asset_effects e JOIN mockcorp_receipts r "
                    "ON r.tenant=e.tenant AND r.key=e.receipt_key WHERE e.request_id=%s "
                    "AND e.operation='code.restore_asset' AND r.status_code=200",
                    (row["id"],),
                ).fetchone()[0]
                == 1
            )


async def test_0017_does_not_invent_historical_parent_bindings(assets):  # noqa: F811
    if os.environ.get("CASEFLOW_PARENT_MIGRATION_CHILD") != "1":
        # Migration archival guards must still protect earlier lifecycle cases.
        # Own another wrapper database rather than downgrade the suite's shared facts.
        await asyncio.to_thread(
            subprocess.run,
            [
                sys.executable,
                "-m",
                "scripts.verify_integration",
                "tests/test_parent_instance_integration.py::"
                "test_0017_does_not_invent_historical_parent_bindings",
                "-q",
                "--tb=short",
            ],
            env={**os.environ, "CASEFLOW_PARENT_MIGRATION_CHILD": "1"},
            check=True,
        )
        return
    c = assets
    _, restore = await source(c, "member")
    key = restore["arguments"]["source_key"]
    url = os.environ["DATABASE_URL"]
    assert "/caseflow_verify_" in url
    # Explicit pre-0017 synthetic conversion in the isolated database only.
    with c["store"]._connect() as conn:
        conn.execute(
            "UPDATE mockcorp_receipts SET response=response-'parent_bindings' "
            "WHERE tenant=%s AND key=%s",
            (c["tenant"], key),
        )
        before_receipt = conn.execute(
            "SELECT response FROM mockcorp_receipts WHERE tenant=%s AND key=%s", (c["tenant"], key)
        ).fetchone()[0]
        before_effect = conn.execute(
            "SELECT changes,after_version,object_bindings FROM "
            "mockcorp_asset_effects WHERE tenant=%s AND receipt_key=%s",
            (c["tenant"], key),
        ).fetchone()
    await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "alembic", "downgrade", "0016_asset_effect_bindings"],
        check=True,
    )
    try:
        await asyncio.to_thread(
            subprocess.run, [sys.executable, "-m", "alembic", "upgrade", "head"], check=True
        )
        with c["store"]._connect() as conn:
            after_receipt = conn.execute(
                "SELECT response FROM mockcorp_receipts WHERE tenant=%s AND key=%s",
                (c["tenant"], key),
            ).fetchone()[0]
            after_effect = conn.execute(
                "SELECT changes,after_version,object_bindings,parent_bindings "
                "FROM mockcorp_asset_effects WHERE tenant=%s AND receipt_key=%s",
                (c["tenant"], key),
            ).fetchone()
        assert after_receipt == before_receipt
        assert after_effect[:3] == before_effect
        assert after_effect[3] is None
        from core.assets.evidence import restoration_source
        from core.tools.grant import GrantError

        async with c["service"].connection() as conn:
            with pytest.raises(GrantError, match="asset_restore_parent_identity_unproven"):
                await restoration_source(
                    conn, c["service"].cipher, c["tenant"], restore["arguments"]
                )
    finally:
        await asyncio.to_thread(
            subprocess.run, [sys.executable, "-m", "alembic", "upgrade", "head"], check=True
        )
