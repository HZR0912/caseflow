"""P4-admission regression: restoration must honour the *current* resource scope.

Real PostgreSQL + real OPA + real MCP child supplier via the shared P3 harness.
A receipt proves what happened; it never grants a write right to a repository,
project or licence that has since moved to another department.
"""

import psycopg
import pytest

from tests.test_asset_inventory_integration import assets, closed, opa_server  # noqa: F401
from tests.test_mcp_asset_integration import choose, finish, submit
from tests.test_p0_p1_http_closure import auth
from tests.test_p3_receipt_boundaries_integration import fresh, recovery, remap
from tests.test_preview_authorization_integration import edit_org

pytestmark = pytest.mark.integration


def swap_repo_department(c, repo):
    """Move ``repo`` front->back, keeping one default repo per department."""

    def transform(org):
        for system in org["systems"]:
            if system["kind"] == "repo_id" and system["resource_id"] == repo:
                system["department_id"] = "back"
                system["owner_id"] = "other"
            elif system["kind"] == "repo_id" and system["department_id"] == "back":
                system["department_id"] = "front"
                system["owner_id"] = "lead"

    return transform


async def restore_effect_count(c, request_id):
    async with c["service"].connection() as conn:
        row = await (
            await conn.execute(
                "SELECT count(*) AS n FROM mockcorp_asset_effects "
                "WHERE tenant=%s AND request_id=%s AND operation='code.restore_asset'",
                (c["tenant"], request_id),
            )
        ).fetchone()
    return row["n"]


async def test_cross_department_restore_is_rejected(assets):  # noqa: F811
    """The reproduced escalation: repo moved to back before a fresh snapshot."""
    c = assets
    foundation, restore = await recovery(c, "code")
    repo = c["refs"]["front", "repo_id"]
    # Leave `emp` with no other membership of this repository.
    await remap(c, "code", "code-0", "emp", "peer")
    await edit_org(c, swap_repo_department(c, repo))
    snapshot = await fresh(c)
    assert all(item["id"] != "repository:" + repo for item in snapshot["systems"]["code"]["items"])
    foundation["arguments"]["snapshot_id"] = snapshot["id"]
    restore["arguments"]["snapshot_id"] = snapshot["id"]

    before = c["store"].snapshot(c["tenant"])
    preview = await c["client"].post(
        "/v1/assets/operations/preview",
        headers=auth("finance"),
        json={"actions": [foundation, restore]},
    )
    assert preview.status_code in {403, 409}, preview.text
    assert preview.json()["detail"] in {
        "asset_restore_parent_out_of_scope",
        "asset_restore_parent_resource_missing",
    }, preview.text
    # Nothing was written by the rejected preparation.
    assert c["store"].snapshot(c["tenant"]) == before
    member_id = c["asset_ids"]["members"][1]
    assert member_id not in c["store"].snapshot(c["tenant"])["members"]
    async with c["service"].connection() as conn:
        count = await (
            await conn.execute(
                "SELECT count(*) AS n FROM mockcorp_asset_effects WHERE tenant=%s "
                "AND operation='code.restore_asset'",
                (c["tenant"],),
            )
        ).fetchone()
    assert count["n"] == 0
    with c["store"]._connect() as conn:
        assert (
            conn.execute(
                "SELECT department_id FROM org_systems WHERE tenant=%s AND kind='repo_id' "
                "AND resource_id=%s",
                (c["tenant"], repo),
            ).fetchone()[0]
            == "back"
        )


async def test_move_after_approval_blocks_supplier_write(assets):  # noqa: F811
    """Prepared and foundation-approved, then the repo moves before access runs."""
    c = assets
    foundation, restore = await recovery(c, "code")
    repo = c["refs"]["front", "repo_id"]
    member_id = c["asset_ids"]["members"][1]
    row = await submit(c, [foundation, restore])
    assert (await choose(c, row, "lead", "foundation")).status_code == 200
    await c["jobs"].run(row["id"])
    # Move the repository after the snapshot/plan was frozen, before access executes.
    await edit_org(c, swap_repo_department(c, repo))
    decision = await choose(c, row, "security", "access")
    assert decision.status_code == 403, decision.text
    assert decision.json()["detail"] == "asset_restore_parent_out_of_scope"
    assert member_id not in c["store"].snapshot(c["tenant"])["members"]
    assert await restore_effect_count(c, row["id"]) == 0


async def test_valid_same_scope_restore_still_succeeds(assets):  # noqa: F811
    """No false negative: a genuinely in-scope receipt must still restore."""
    c = assets
    foundation, restore = await recovery(c, "code")
    member_id = c["asset_ids"]["members"][1]
    assert member_id not in c["store"].snapshot(c["tenant"])["members"]
    row = await submit(c, [foundation, restore])
    await finish(c, row, "security")
    state = c["store"].snapshot(c["tenant"])
    assert state["members"][member_id]["repo_id"] == c["refs"]["front", "repo_id"]
    assert await restore_effect_count(c, row["id"]) == 1


async def test_missing_parent_resource_is_rejected(assets):  # noqa: F811
    """A removed repository cannot be recovered from the receipt either."""
    from tests.test_mcp_asset_versions_integration import external_edit

    c = assets
    foundation, restore = await recovery(c, "code")
    repo = c["refs"]["front", "repo_id"]
    external_edit(c, "repos", repo, None)
    preview = await c["client"].post(
        "/v1/assets/operations/preview",
        headers=auth("finance"),
        json={"actions": [foundation, restore]},
    )
    assert preview.status_code in {403, 409}, preview.text
    assert preview.json()["detail"] == "asset_restore_parent_resource_missing"
    assert c["asset_ids"]["members"][1] not in c["store"].snapshot(c["tenant"])["members"]


async def test_restore_then_move_is_not_misreported(assets):  # noqa: F811
    """If restoration commits first, the later migration is not a false alarm."""
    c = assets
    foundation, restore = await recovery(c, "code")
    repo = c["refs"]["front", "repo_id"]
    row = await submit(c, [foundation, restore])
    await finish(c, row, "security")
    member_id = c["asset_ids"]["members"][1]
    assert c["store"].snapshot(c["tenant"])["members"][member_id]["repo_id"] == repo
    assert await restore_effect_count(c, row["id"]) == 1
    # A normal, later organization change must not retroactively fail the request.
    await edit_org(c, swap_repo_department(c, repo))
    await c["jobs"].run(row["id"])
    detail = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("finance"))
    assert detail.json()["status"] == "succeeded", detail.text
    assert await restore_effect_count(c, row["id"]) == 1


async def test_resource_scope_share_lock_serializes_org_migration(assets):  # noqa: F811
    """Deterministic lock proof: migration cannot commit between read and write."""
    c = assets
    repo = c["refs"]["front", "repo_id"]
    url = c["store"].url
    blocked = False
    with psycopg.connect(url) as holder:
        holder.execute("BEGIN")
        holder.execute(
            "SELECT department_id FROM org_systems WHERE tenant=%s AND kind='repo_id' "
            "AND resource_id=%s FOR SHARE",
            (c["tenant"], repo),
        ).fetchone()
        with psycopg.connect(url) as mover:
            mover.execute("SET LOCAL lock_timeout='400ms'")
            try:
                mover.execute(
                    "UPDATE org_systems SET department_id='back' WHERE tenant=%s "
                    "AND kind='repo_id' AND resource_id=%s",
                    (c["tenant"], repo),
                )
            except psycopg.errors.LockNotAvailable:
                blocked = True
            finally:
                mover.rollback()
        holder.rollback()
    assert blocked, "org migration was not serialized against the scope share lock"
