"""D6 deterministic candidates continue through original independent P6 business chain."""

import asyncio
from copy import deepcopy

import pytest

from tests.d6_business_support import execute, original_reviews, receipts, submit_candidate
from tests.test_asset_inventory_integration import closed, opa_server
from tests.test_d2_assistant_integration import BASE, ok
from tests.test_d6_personnel_integration import investigate, propose, setup
from tests.test_p0_p1_http_closure import auth

__all__ = ["closed", "opa_server"]
pytestmark = pytest.mark.integration


@pytest.mark.parametrize("operation", ["offboarding", "role_change", "temporary_access"])
async def test_candidate_full_original_chain_and_actual_resource_sets(closed, operation):
    c = closed
    # One reconciled P5 identity with confirmed-none money reaches a legal full terminal state.
    await setup(c, "role_change")
    before = deepcopy(c["store"].snapshot(c["tenant"]))
    sid, result = await investigate(c, operation)
    assert result["status"] == "completed", result
    draft = result["result"]["decision"]["personnel_draft"]
    proposal = ok(await propose(c, sid, draft["request"]))
    pid = await submit_candidate(c, sid, proposal)
    assert c["store"].snapshot(c["tenant"]) == before
    reviewed = await original_reviews(c, pid, draft)
    final = await execute(c, reviewed)
    assert final["status"] == "completed", final
    eid = final["execution"]["id"]
    evidence = await receipts(c, eid)
    state = c["store"].snapshot(c["tenant"])
    _, source, permanent, target_repo = c["d6_source"]
    uid = source["external_account_id"]
    if operation == "offboarding":
        assert not state["users"][uid]["active"]
        assert all(m["user_id"] != uid for m in state["members"].values())
        assert all(
            t["assignee_id"] != uid for t in state["tickets"].values() if t["status"] != "closed"
        )
    else:
        assert state["users"][uid]["active"] and permanent in state["members"]
        additions = {
            mid: m
            for mid, m in state["members"].items()
            if m["user_id"] == uid and m["repo_id"] == target_repo
        }
        assert len(additions) == 1
        if operation == "temporary_access":
            assert all(state["members"].get(k) == v for k, v in before["members"].items())
            assert state["tickets"] == before["tickets"]
        else:
            assert all(
                m["repo_id"] != c["refs"]["front", "repo_id"] or m["user_id"] != uid
                for m in state["members"].values()
            )
        async with c["service"].connection() as conn:
            grants = await (
                await conn.execute(
                    "SELECT * FROM onboarding_temporary_grants WHERE request_id=%s", (eid,)
                )
            ).fetchall()
            member = await (
                await conn.execute(
                    "SELECT department_id FROM org_members WHERE tenant=%s AND id='emp'",
                    (c["tenant"],),
                )
            ).fetchone()
            hr = await (
                await conn.execute(
                    "SELECT job_role FROM hr_personnel_records WHERE tenant=%s AND person_id='emp'",
                    (c["tenant"],),
                )
            ).fetchone()
        assert len(grants) == 1 and grants[0]["source_receipt_key"]
        assert member["department_id"] == ("front" if operation == "temporary_access" else "back")
        assert hr["job_role"] == (
            "engineer" if operation == "temporary_access" else "destination_engineer"
        )
        if operation == "temporary_access":
            from datetime import datetime

            from core.assets.scope import checked_scope

            assert grants[0]["expires_at"] == datetime.fromisoformat(
                draft["request"]["access_expires_at"]
            )
            async with c["service"].connection() as conn:
                scope = await checked_scope(
                    conn,
                    c["service"].policy,
                    c["service"].current_subject("hr", c["tenant"]),
                    "emp",
                )
            assert target_repo in scope.systems["code"].resource_ids
    await asyncio.gather(c["jobs"].run(eid), c["jobs"].run(eid))
    assert c["store"].snapshot(c["tenant"]) == state
    assert await receipts(c, eid) == evidence


async def test_external_resource_change_invalidates_model_candidate(closed):
    c = closed
    await setup(c, "role_change")
    sid, result = await investigate(c, "role_change")
    draft = result["result"]["decision"]["personnel_draft"]
    repo = c["refs"]["front", "repo_id"]
    async with c["service"].connection() as conn:
        metadata = await (
            await conn.execute(
                "SELECT version,data FROM mockcorp_asset_metadata WHERE tenant=%s "
                "AND system='code' AND resource_id=%s",
                (c["tenant"], repo),
            )
        ).fetchone()
    response = await c["client"].put(
        "/v1/assets/metadata",
        headers=auth("security"),
        json=dict(
            system="code",
            resource_id=repo,
            department_id="front",
            expected_version=metadata["version"],
            facts={
                **metadata["data"],
                "responsibilities": {"permanent-owner": ["D6 changed duty"]},
            },
        ),
    )
    assert response.status_code == 200, response.text
    assert (await propose(c, sid, draft["request"])).status_code == 409
    recovered = await c["client"].get(
        BASE + f"/{sid}/runs/{result['turn_key']}", headers=auth("hr")
    )
    assert recovered.status_code == 200
    assert recovered.json()["status"] == "waiting" and not recovered.json()["result"]["decision"]
