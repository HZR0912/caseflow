"""Personnel re-confirmation and projection crashes retain immutable history."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from core.access_lifecycle import personnel

from tests.test_access_lifecycle_integration import advance, fixture
from tests.test_asset_inventory_integration import assets, closed, opa_server  # noqa: F401
from tests.test_p0_p1_http_closure import auth
from tests.test_p6_personnel_integration import confirm, detail, handover, intake
from tests.test_stage_workflow_integration import choose

pytestmark = pytest.mark.integration


async def test_hr_reconfirmation_cannot_race_active_preparation(assets, monkeypatch):  # noqa: F811
    from core.assets.service import InventoryService

    c = assets
    await fixture(c)
    row = await confirm(c, await intake(c))
    discovered, release = asyncio.Event(), asyncio.Event()
    original = InventoryService.create

    async def pause(*args, **kwargs):
        result = await original(*args, **kwargs)
        discovered.set()
        await release.wait()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(InventoryService, "create", pause)
        worker = asyncio.create_task(c["jobs"].run("personnel:" + row["id"]))
        try:
            await asyncio.wait_for(discovered.wait(), 45)
            response = await c["client"].post(
                f"/v1/personnel/requests/{row['id']}/hr-confirmation",
                headers=auth("hr"),
                json=dict(
                    expected_version=row["version"],
                    effective_at=(datetime.now(UTC) + timedelta(days=1)).isoformat(),
                    departure_type="resignation",
                    employment_status="confirmed_departing",
                ),
            )
            assert response.status_code == 409, response.text
            assert response.json()["detail"] == "personnel_busy_retry"
        finally:
            release.set()
            await asyncio.wait_for(worker, 60)
    result = await detail(c, row)
    assert result["status"] == "waiting_receivers" and result["version"] == row["version"]
    assert not result["execution"]


async def test_hr_reconfirmation_creates_new_case_without_rewriting_old_facts(assets):  # noqa: F811
    c = assets
    await fixture(c)
    row = await confirm(c, await intake(c))
    await c["jobs"].run("personnel:" + row["id"])
    async with c["service"].connection() as conn:
        old = await (
            await conn.execute(
                "SELECT preparation FROM personnel_requests WHERE id=%s", (row["id"],)
            )
        ).fetchone()
        original_case = await (
            await conn.execute(
                "SELECT * FROM access_lifecycle_cases WHERE id=%s",
                (old["preparation"]["body"]["case_id"],),
            )
        ).fetchone()
    before = c["store"].snapshot(c["tenant"])
    row = await confirm(c, await detail(c, row), datetime.now(UTC) - timedelta(seconds=10))
    await c["jobs"].run("personnel:" + row["id"])
    result = await detail(c, row)
    assert result["status"] == "waiting_receivers" and result["reason"] is None, result
    async with c["service"].connection() as conn:
        current = await (
            await conn.execute(
                "SELECT preparation FROM personnel_requests WHERE id=%s", (row["id"],)
            )
        ).fetchone()
        preserved = await (
            await conn.execute(
                "SELECT * FROM access_lifecycle_cases WHERE id=%s", (original_case["id"],)
            )
        ).fetchone()
    assert current["preparation"]["body"]["case_id"] != original_case["id"]
    assert preserved == original_case
    assert c["store"].snapshot(c["tenant"]) == before
    assert len([e for e in result["events"] if "snapshot_id" in e["summary"]]) == 2


async def test_reassignment_requires_new_acceptance_and_keeps_both_events(assets):  # noqa: F811
    c = assets
    await fixture(c)
    row = await confirm(c, await intake(c))
    await c["jobs"].run("personnel:" + row["id"])
    row = await detail(c, row)
    recipients = [
        dict(
            system=k.split("/", 1)[0],
            resource_id=k.split("/", 1)[1],
            account_id=k.split("/")[0] + "-2",
        )
        for k in row["required_recipients"]
    ]
    key = recipients[0]["system"] + "/" + recipients[0]["resource_id"]
    for _ in range(2):
        response = await c["client"].put(
            f"/v1/personnel/requests/{row['id']}/recipients",
            headers=auth("hr"),
            json=dict(expected_version=row["version"], recipients=recipients),
        )
        assert response.status_code == 200, response.text
        row = response.json()
        response = await c["client"].post(
            f"/v1/personnel/requests/{row['id']}/acceptance",
            headers=auth("peer"),
            json=dict(
                expected_version=row["version"],
                resource_key=key,
                account_id=recipients[0]["account_id"],
            ),
        )
        assert response.status_code == 200, response.text
        replay = await c["client"].post(
            f"/v1/personnel/requests/{row['id']}/acceptance",
            headers=auth("peer"),
            json=dict(
                expected_version=row["version"],
                resource_key=key,
                account_id=recipients[0]["account_id"],
            ),
        )
        assert replay.status_code == 200, replay.text
    result = await detail(c, row)
    accepted = [e for e in result["events"] if e["status"] == "recipient_accepted"]
    assert len(accepted) == 2 and accepted[0]["id"] != accepted[1]["id"]
    assert not result["execution"]


async def test_completed_execution_projection_event_is_atomic_and_rescanned(assets, monkeypatch):  # noqa: F811
    c = assets
    await fixture(c)
    row = await handover(c, await confirm(c, await intake(c)))
    response = await c["client"].get(
        "/v1/approval-requests/" + row["execution"]["id"], headers=auth("finance")
    )
    assert response.status_code == 200, response.text
    execution = response.json()
    for gate in ("foundation", "access", "finance"):
        assert (await advance(c, execution, gate))["status"] != "blocked"
    assert (await choose(c, execution, "hr", "identity")).status_code == 200
    before_status = (await detail(c, row))["status"]
    original = personnel.event

    class ProjectionCrash(BaseException):
        pass

    async def fail_event(conn, current, key, *args, **kwargs):
        if key.startswith("execution:succeeded"):
            raise ProjectionCrash()
        return await original(conn, current, key, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(personnel, "event", fail_event)
        with pytest.raises(ProjectionCrash):
            await c["jobs"].run(execution["id"])
    result = await detail(c, row)
    assert result["execution"]["status"] == "succeeded", result
    assert result["status"] == before_status, "state must roll back with its missing event"
    committed = c["store"].snapshot(c["tenant"])
    await c["jobs"].due()
    result = await detail(c, row)
    assert result["status"] == "partial_complete", result
    assert len(result["execution"]["effects"]) == 5
    assert (
        len([e for e in result["events"] if e["summary"].get("execution_status") == "succeeded"])
        == 1
    )
    await c["jobs"].due()
    assert len((await detail(c, row))["events"]) == len(result["events"])
    assert c["store"].snapshot(c["tenant"]) == committed
