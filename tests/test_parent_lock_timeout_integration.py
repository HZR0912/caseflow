"""Actual OrganizationService lock timeout under a real MCP restoration transaction."""

import asyncio
from contextlib import asynccontextmanager

import pytest
from core.errors import ApprovalError
from core.tools import mcp_gateway

from tests.test_asset_inventory_integration import assets, closed, opa_server  # noqa: F401
from tests.test_mcp_asset_integration import choose
from tests.test_p0_p1_http_closure import auth
from tests.test_parent_instance_integration import move, parent, prepare_access, source, wait_for

pytestmark = pytest.mark.integration


async def test_real_org_lock_timeout_rolls_back_and_can_retry(assets, monkeypatch, tmp_path):  # noqa: F811
    c = assets
    foundation, restore = await source(c, "member")
    row = await prepare_access(c, [foundation, restore])
    decision = await choose(c, row, "security", "access")
    assert decision.status_code == 200, decision.text
    root = tmp_path / "held-restore"
    original_params = mcp_gateway.StdioServerParameters

    def params(**kwargs):
        kwargs["args"] = ["-m", "tests.mcp_scope_barrier"]
        kwargs["env"] = {**kwargs["env"], "CASEFLOW_TEST_SCOPE_BARRIER": str(root)}
        return original_params(**kwargs)

    monkeypatch.setattr(mcp_gateway, "StdioServerParameters", params)
    original_session = c["service"].session

    class Proxy:
        def __init__(self, conn):
            self.conn = conn

        def __getattr__(self, name):
            return getattr(self.conn, name)

        async def execute(self, query, params=None):
            if query.startswith("SELECT pg_advisory_xact_lock(hashtextextended"):
                await self.conn.execute("SET LOCAL lock_timeout='400ms'")
            return await self.conn.execute(query, params)

    @asynccontextmanager
    async def session(key=None):
        async with original_session(key) as (conn, graph):
            yield (Proxy(conn) if key == "organization:" + c["tenant"] else conn), graph

    monkeypatch.setattr(c["service"], "session", session)
    with c["store"]._connect() as conn:
        old_version = conn.execute(
            "SELECT version FROM org_versions WHERE tenant=%s", (c["tenant"],)
        ).fetchone()[0]
    writer = asyncio.create_task(c["jobs"].run(row["id"]))
    try:
        await wait_for(lambda: root.with_suffix(".reached").exists())
        with pytest.raises(ApprovalError, match="approval_storage_unavailable") as error:
            await move(c, "member")
        assert error.value.status == 503
        with c["store"]._connect() as conn:
            assert (
                conn.execute(
                    "SELECT version FROM org_versions WHERE tenant=%s", (c["tenant"],)
                ).fetchone()[0]
                == old_version
            )
            assert (
                conn.execute(
                    "SELECT department_id FROM org_systems WHERE tenant=%s "
                    "AND kind='repo_id' AND resource_id=%s",
                    (c["tenant"], parent(c, "member")[1]),
                ).fetchone()[0]
                == "front"
            )
    finally:
        root.with_suffix(".release").write_text("commit")
        await asyncio.wait_for(writer, 30)
    detail = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("finance"))
    assert detail.json()["status"] == "succeeded", detail.text
    await move(c, "member")
    with c["store"]._connect() as conn:
        assert (
            conn.execute(
                "SELECT version FROM org_versions WHERE tenant=%s", (c["tenant"],)
            ).fetchone()[0]
            == old_version + 1
        )
        assert (
            conn.execute(
                "SELECT count(*) FROM mockcorp_asset_effects WHERE request_id=%s "
                "AND operation='code.restore_asset'",
                (row["id"],),
            ).fetchone()[0]
            == 1
        )
