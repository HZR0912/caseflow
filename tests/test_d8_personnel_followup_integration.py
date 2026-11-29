"""Original personnel event commits remain safe incremental cursor boundaries."""

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest
from core.access_lifecycle.personnel import event

from tests.test_asset_inventory_integration import assets, closed, opa_server
from tests.test_d2_assistant_integration import BASE, ok, post
from tests.test_d6_personnel_integration import investigate, propose, setup
from tests.test_p0_p1_http_closure import auth

__all__ = ["assets", "closed", "opa_server"]
pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[1]


async def test_personnel_feed_rechecks_original_scope_and_serializes_event_commits(assets):
    c = assets
    await setup(c)
    sid, result = await investigate(c)
    proposal = ok(await propose(c, sid, result["result"]["decision"]["personnel_draft"]["request"]))
    confirmation = ok(
        await post(
            c,
            f"/{sid}/confirmations",
            dict(
                confirmation_key=str(uuid4()),
                expected_version=2,
                revision=1,
                proposal_digest=proposal["proposal_digest"],
            ),
            "hr",
        )
    )
    submitted = ok(
        await post(
            c,
            f"/{sid}/submissions",
            dict(
                confirmation_id=confirmation["confirmation_id"],
            ),
            "hr",
            key=confirmation["confirmation_id"],
        )
    )
    rid = submitted["request_ref"]["id"]
    path = BASE + f"/{sid}/followup/personnel/{rid}"
    first = ok(await c["client"].get(path, headers=auth("hr")))
    assert first["facts"]["progress"]["state"] == "waiting_others"
    assert (await c["client"].get(path, headers=auth("emp"))).status_code == 404
    held, release = asyncio.Event(), asyncio.Event()
    row = dict(id=rid, tenant=c["tenant"])

    async def writer_one():
        async with c["service"].connection() as conn, conn.transaction():
            await event(conn, row, "d8:first", "waiting_hr", "hr")
            held.set()
            await release.wait()

    async def writer_two():
        await held.wait()
        async with c["service"].connection() as conn:
            await event(conn, row, "d8:second", "waiting_hr", "hr")
            await event(conn, row, "d8:second", "waiting_hr", "hr")

    one, two = asyncio.create_task(writer_one()), asyncio.create_task(writer_two())
    await asyncio.wait_for(held.wait(), 5)
    try:
        during = ok(
            await c["client"].get(path, headers=auth("hr"), params={"cursor": first["cursor"]})
        )
        assert during["events"] == []
    finally:
        release.set()
    await asyncio.wait_for(asyncio.gather(one, two), 10)
    after = ok(await c["client"].get(path, headers=auth("hr"), params={"cursor": during["cursor"]}))
    assert len(after["events"]) == 2
    assert after["events"][0]["sequence"] < after["events"][1]["sequence"]
    assert after["fact_version"] == first["fact_version"]


async def test_model_disabled_expiry_retains_auditable_grant_and_receipts(closed):
    from tests.test_p6_expiry_integration import (
        test_single_permission_expiry_runs_without_second_manager_and_preserves_login as expiry,
    )

    c = closed
    c["holder"][0] = c["holder"][0].model_copy(
        update={"assistant_model_enabled": False, "planning_providers": []}
    )
    # Reuse the original P6 path, actual MCP effect and unchanged business assertions.
    await expiry(c)
    async with c["service"].connection() as conn:
        grants = await (
            await conn.execute(
                "SELECT id,request_id,person_id,status,grant_version,source_receipt_key,"
                "authority_actor,expires_at FROM onboarding_temporary_grants WHERE tenant=%s",
                (c["tenant"],),
            )
        ).fetchall()
        runs = await (
            await conn.execute(
                "SELECT e.request_id,e.journal FROM execution_runs e "
                "JOIN approval_requests a ON a.id=e.request_id WHERE a.tenant=%s",
                (c["tenant"],),
            )
        ).fetchall()
        keys = [s["key"] for r in runs for s in r["journal"]["steps"] if s.get("key")]
        receipts = await (
            await conn.execute(
                "SELECT key,status_code,response->>'operation' AS operation,"
                "response->>'dry_run' AS dry_run FROM mockcorp_receipts "
                "WHERE tenant=%s AND key=ANY(%s)",
                (c["tenant"], keys),
            )
        ).fetchall()
    assert len(grants) == 1 and grants[0]["status"] == "expired"
    assert len([r for r in receipts if r["operation"] == "code.revoke_member"]) == 1
    output = ROOT / "tmp/d8-20261109/model-off-expiry-business.json"
    output.write_text(
        json.dumps(
            dict(
                model_enabled=False,
                providers=0,
                model_calls=0,
                grants=grants,
                receipts=receipts,
                executions=[
                    dict(request_id=r["request_id"], status=r["journal"]["status"]) for r in runs
                ],
                retained_supplier=c["store"].snapshot(c["tenant"]),
                fault="original P6 shortened grant deadline; actual MCP worker expiry",
            ),
            default=str,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
