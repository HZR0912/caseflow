"""Renewal ordering at approved and actual atomic MCP expiry boundaries."""

import asyncio
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta

import pytest
from core.access_lifecycle.personnel import stable_id
from core.tools import mcp_gateway
from core.tools.mcp_gateway import McpToolGateway

from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p6_expiry_integration import authorize, source

pytestmark = pytest.mark.integration
__all__ = ["closed", "opa_server"]


async def prepared(c):
    grant, _ = await source(c)
    await authorize(c, grant)
    request_id = "personnel:" + stable_id(f"expiry:{grant['id']}:{grant['grant_version']}")
    assert request_id in await c["jobs"].due()
    await c["jobs"].run(request_id)
    response = await c["client"].get(
        "/v1/personnel/requests/" + request_id.split(":", 1)[1], headers=auth("emp")
    )
    assert response.status_code == 200, response.text
    row = response.json()
    assert row["reason"] is None and row["execution"], row
    return grant, row["execution"]["id"]


async def renewal(c, grant):
    return await c["client"].post(
        f"/v1/personnel/temporary-grants/{grant['id']}/renewal",
        headers=auth("security"),
        json=dict(
            expected_version=grant["grant_version"],
            expires_at=(datetime.now(UTC) + timedelta(days=5)).isoformat(),
            reason="Explicit extension concurrent with expiry",
        ),
    )


async def test_renewal_after_expiry_credential_before_call_prevents_write(closed):
    c = closed
    grant, request_id = await prepared(c)
    response = await renewal(c, grant)
    assert response.status_code == 200, response.text
    before = c["store"].snapshot(c["tenant"])
    await c["jobs"].run(request_id)
    assert c["store"].snapshot(c["tenant"]) == before
    async with c["service"].connection() as conn:
        job = await (
            await conn.execute(
                "SELECT status,last_error FROM background_jobs WHERE request_id=%s", (request_id,)
            )
        ).fetchone()
        count = await (
            await conn.execute(
                "SELECT count(*) AS n FROM mockcorp_asset_effects WHERE request_id=%s",
                (request_id,),
            )
        ).fetchone()
    assert job["status"] == "blocked" and job["last_error"] == "expiry_grant_superseded_or_inactive"
    assert count["n"] == 0


@pytest.mark.parametrize("change", ["authority_revoked", "hr_version_changed"])
async def test_expiry_rechecks_current_authority_and_personnel_before_effect(closed, change):
    c = closed
    _, request_id = await prepared(c)
    before = c["store"].snapshot(c["tenant"])
    # Synthetic external changes after approval/credential issuance; no fabricated effects.
    async with c["service"].connection() as conn:
        if change == "authority_revoked":
            await conn.execute(
                "UPDATE org_members SET active=false WHERE tenant=%s AND id='security'",
                (c["tenant"],),
            )
        else:
            await conn.execute(
                "UPDATE hr_personnel_records SET version=version+1,"
                "employment_end=employment_end+interval '1 day' "
                "WHERE tenant=%s AND person_id='emp'",
                (c["tenant"],),
            )
    await c["jobs"].run(request_id)
    assert c["store"].snapshot(c["tenant"]) == before
    async with c["service"].connection() as conn:
        job = await (
            await conn.execute(
                "SELECT status,last_error FROM background_jobs WHERE request_id=%s",
                (request_id,),
            )
        ).fetchone()
        count = await (
            await conn.execute(
                "SELECT count(*) AS n FROM mockcorp_asset_effects WHERE request_id=%s",
                (request_id,),
            )
        ).fetchone()
    assert job["status"] == "blocked" and job["last_error"]
    assert count["n"] == 0


async def test_actual_expiry_transaction_serializes_renewal_and_preserves_effect(
    closed, monkeypatch, tmp_path
):
    c = closed
    grant, request_id = await prepared(c)
    root = tmp_path / "expiry-transaction"
    original = mcp_gateway.StdioServerParameters

    def params(**kwargs):
        kwargs["args"] = ["-m", "tests.mcp_expiry_barrier"]
        kwargs["env"] = {**kwargs["env"], "CASEFLOW_TEST_EXPIRY_BARRIER": str(root)}
        return original(**kwargs)

    monkeypatch.setattr(mcp_gateway, "StdioServerParameters", params)
    writer = asyncio.create_task(c["jobs"].run(request_id))
    extension = None
    try:
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if root.with_suffix(".reached").exists():
                break
            assert not writer.done(), writer.exception() if writer.done() else ""
            await asyncio.sleep(0.025)
        assert root.with_suffix(".reached").exists(), "actual MCP transaction was not reached"
        extension = asyncio.create_task(renewal(c, grant))
        await asyncio.sleep(0.15)
        assert not extension.done(), "renewal must wait for the actual expiry transaction"
    finally:
        root.with_suffix(".release").write_text("commit actual effect")
        await asyncio.wait_for(writer, 30)
    response = await asyncio.wait_for(extension, 10)
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "temporary_grant_not_renewable"
    async with c["service"].connection() as conn:
        effects = await (
            await conn.execute(
                "SELECT * FROM mockcorp_asset_effects WHERE request_id=%s", (request_id,)
            )
        ).fetchall()
    assert len(effects) == 1 and effects[0]["operation"] == "code.revoke_member"
    assert all(u["active"] for u in c["store"].snapshot(c["tenant"])["users"].values())


async def test_commit_before_journal_crash_reconciles_original_receipt(closed, monkeypatch):
    c = closed
    _, request_id = await prepared(c)
    original = McpToolGateway.call

    class WorkerCrash(BaseException):
        pass

    async def committed(gateway, step, args, key, *, dry_run=False):
        result = await original(gateway, step, args, key, dry_run=dry_run)
        if not dry_run and result.status == "succeeded":
            raise WorkerCrash()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(McpToolGateway, "call", committed)
        with pytest.raises(WorkerCrash):
            await c["jobs"].run(request_id)
    before = c["store"].snapshot(c["tenant"])
    await c["jobs"].run(request_id)
    response = await c["client"].get("/v1/approval-requests/" + request_id, headers=auth("finance"))
    assert response.json()["status"] == "succeeded", response.text
    assert not any(e.get("outcome_unknown") for e in response.json()["execution"]["steps"])
    assert c["store"].snapshot(c["tenant"]) == before
    async with c["service"].connection() as conn:
        count = await (
            await conn.execute(
                "SELECT count(*) AS n FROM mockcorp_asset_effects WHERE request_id=%s",
                (request_id,),
            )
        ).fetchone()
    assert count["n"] == 1


async def test_actual_expiry_worker_kill_and_fresh_process_scan(closed, tmp_path):
    c = closed
    _, request_id = await prepared(c)
    settings = c["holder"][0]
    config = settings.model_dump(mode="json", exclude={"planning_providers"})
    for name in ("execution_encryption_key", "provider_grant_secret", "provider_service_identity"):
        config[name] = getattr(settings, name).get_secret_value()
    env = {
        **os.environ,
        "CASEFLOW_MCP_SETTINGS": json.dumps(config),
        "CASEFLOW_MCP_REQUEST_ID": request_id,
    }
    marker = tmp_path / "expiry-committed"
    process = await asyncio.to_thread(
        subprocess.Popen,
        [sys.executable, "-m", "tests.p6_worker_process", "crash", str(marker)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    try:
        deadline = time.monotonic() + 75
        while not marker.exists() and time.monotonic() < deadline:
            if process.poll() is not None:
                _, err = await asyncio.to_thread(process.communicate, timeout=5)
                pytest.fail(err.decode(errors="replace")[-1500:])
            await asyncio.sleep(0.05)
        assert marker.exists(), "real process never reached the actual MCP commit"
        process.kill()
        await asyncio.to_thread(process.communicate, timeout=10)
        assert process.returncode != 0
    finally:
        if process.poll() is None:
            process.kill()
            await asyncio.to_thread(process.communicate, timeout=10)
    before = c["store"].snapshot(c["tenant"])
    async with c["service"].connection() as conn:
        credential = await (
            await conn.execute(
                "SELECT credential,issued_at,expires_at FROM approval_gates "
                "WHERE request_id=%s AND gate_id='access'",
                (request_id,),
            )
        ).fetchone()
    for _ in range(2):
        restarted = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "tests.p6_worker_process", "drain", str(marker)],
            env=env,
            capture_output=True,
            timeout=75,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        assert restarted.returncode == 0, restarted.stderr.decode(errors="replace")[-1500:]
    assert c["store"].snapshot(c["tenant"]) == before
    async with c["service"].connection() as conn:
        current = await (
            await conn.execute(
                "SELECT credential,issued_at,expires_at FROM approval_gates "
                "WHERE request_id=%s AND gate_id='access'",
                (request_id,),
            )
        ).fetchone()
        effects = await (
            await conn.execute(
                "SELECT operation FROM mockcorp_asset_effects WHERE request_id=%s",
                (request_id,),
            )
        ).fetchall()
    assert current == credential
    assert effects == [{"operation": "code.revoke_member"}]
    response = await c["client"].get(
        "/v1/approval-requests/" + request_id,
        headers=auth("finance"),
    )
    assert response.status_code == 200 and response.json()["status"] == "succeeded", response.text
