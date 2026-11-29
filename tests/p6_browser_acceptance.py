"""Actual employee/HR/receiver/manager pages and persistent worker/MCP effects."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from tests.p5_browser_acceptance import ROOT, LiveApplication
from tests.test_access_lifecycle_integration import fixture
from tests.test_asset_inventory_integration import assets, closed, opa_server  # noqa: F401
from tests.test_p0_p1_http_closure import auth
from tests.test_p6_dual_scope_integration import setup_transfer

pytestmark = pytest.mark.integration


class PersonnelApplication(LiveApplication):
    async def page(self, action, actor="emp", **kwargs):
        output = self.output / f"p6-{self.browser_count:02d}-{action}-{actor}"
        self.browser_count += 1
        config = dict(baseUrl=self.url, output=str(output), action=action, actor=actor, **kwargs)
        runtime = self.output / "browser-runtime"
        runtime.mkdir(exist_ok=True)
        result = await asyncio.to_thread(
            subprocess.run,
            [shutil.which("node"), str(ROOT / "scripts/p6_browser_acceptance.mjs")],
            env={
                **self.env,
                "CASEFLOW_P6_BROWSER": json.dumps(config),
                "TMP": str(runtime),
                "TEMP": str(runtime),
            },
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=100,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        assert result.returncode == 0, f"{result.stderr}\nEvidence: {output}"
        report = json.loads((output / "browser.json").read_text(encoding="utf-8"))
        assert report["result"] == "passed", report
        return report

    async def personnel_until(self, request_id, status):
        deadline = time.monotonic() + 90
        last = None
        while time.monotonic() < deadline:
            response = await self.client.get(
                "/v1/personnel/requests/" + request_id, headers=auth("emp")
            )
            assert response.status_code == 200, response.text
            last = response.json()
            if last["status"] == status:
                return last
            await asyncio.sleep(0.3)
        raise AssertionError(last)


async def prepare(live):
    effective = (datetime.now(ZoneInfo("Asia/Shanghai")) - timedelta(minutes=1)).strftime(
        "%Y-%m-%dT%H:%M"
    )
    submitted = await live.page("submit", effective=effective)
    request_id = submitted["submission"]["id"]
    await live.page("confirm", "hr", effective=effective)
    await live.personnel_until(request_id, "waiting_receivers")
    await live.page("assign", "hr")
    await live.page("accept", "peer")
    await live.page("review", "lead")
    row = await live.personnel_until(request_id, "waiting_manager")
    live.request_ids.append(row["execution"]["id"])
    return request_id, row["execution"]["id"]


async def test_real_employee_hr_handover_pages_restart_and_receipts(assets):  # noqa: F811
    c = assets
    await fixture(c)
    live = PersonnelApplication(c, "p6-offboarding-success")
    try:
        await live.start_api()
        live.start_worker()
        intake_id, execution_id = await prepare(live)
        await live.browser("approve", "lead", execution_id)
        await live.until(execution_id, "awaiting_approval", "access", actor="finance")
        old = [live.api.pid, live.worker.pid]
        live.stop(live.worker)
        live.stop(live.api)
        await live.start_api("api-restarted")
        live.start_worker("worker-restarted")
        await live.page("observe", expectedText="已确认效果", refresh=True)
        for actor, gate in (("security", "finance"), ("plain_finance", "identity")):
            await live.browser("approve", actor, execution_id)
            await live.until(execution_id, "awaiting_approval", gate, actor="finance")
        await live.browser("approve", "hr", execution_id)
        await live.until(execution_id, "succeeded", actor="finance")
        row = await live.personnel_until(intake_id, "partial_complete")
        await live.page("observe", expectedText="部分完成", refresh=True, mobile=True)
        state = c["store"].snapshot(c["tenant"])
        assert not state["users"][c["asset_ids"]["users"][1]]["active"]
        assert c["asset_ids"]["members"][1] not in state["members"]
        assert not state["seats"][c["asset_ids"]["seats"][1]]["active"]
        assert (
            state["tickets"][c["asset_ids"]["tickets"][1]]["assignee_id"]
            == c["asset_ids"]["users"][2]
        )
        assert len(row["execution"]["effects"]) == 5
        live.report(
            dict(
                result="passed",
                intake_id=intake_id,
                execution_id=execution_id,
                before_restart_pids=old,
                after_restart_pids=[live.api.pid, live.worker.pid],
                successful_receipts=5,
                subscription="pending_disposal_not_refunded",
                transport="actual HTTP pages + PostgreSQL + OPA + worker + MCP stdio",
            )
        )
    finally:
        await live.close()


async def test_real_pages_preserve_handover_effects_when_receiver_leaves(assets):  # noqa: F811
    c = assets
    await fixture(c)
    live = PersonnelApplication(c, "p6-offboarding-blocked")
    try:
        await live.start_api()
        live.start_worker()
        intake_id, execution_id = await prepare(live)
        await live.browser("approve", "lead", execution_id)
        await live.until(execution_id, "awaiting_approval", "access", actor="finance")
        response = await live.client.get("/v1/memory/organization", headers=auth("admin"))
        assert response.status_code == 200, response.text
        organization = response.json()
        response = await live.client.put(
            "/v1/memory/organization",
            headers=auth("admin"),
            json=dict(
                expected_version=organization["version"],
                departments=organization["departments"],
                systems=organization["systems"],
                members=[
                    {**m, "active": False} if m["id"] == "peer" else m
                    for m in organization["members"]
                ],
            ),
        )
        assert response.status_code == 200, response.text
        await live.browser("approve", "security", execution_id)
        await live.until(execution_id, "blocked", actor="finance")
        row = await live.personnel_until(intake_id, "partial_complete")
        await live.page("observe", expectedText="部分完成", refresh=True)
        effects = row["execution"]["effects"]
        assert {e["operation"] for e in effects} == {
            "code.transfer_owner",
            "ticket.transfer_assignee",
        }
        state = c["store"].snapshot(c["tenant"])
        assert state["users"][c["asset_ids"]["users"][1]]["active"]
        assert c["asset_ids"]["members"][1] in state["members"]
        assert state["seats"][c["asset_ids"]["seats"][1]]["active"]
        live.report(
            dict(
                result="passed",
                intake_id=intake_id,
                execution_id=execution_id,
                retained_receipts=2,
                forbidden_effects=0,
                fault="recipient disabled through actual organization API after handover",
            )
        )
    finally:
        await live.close()


@pytest.mark.parametrize("outcome", ["success", "recovery"])
async def test_real_cross_department_pages_and_failure_recovery(closed, outcome):  # noqa: F811
    c = closed
    _, grant, permanent, repo_id = await setup_transfer(c, start=False)
    before = c["store"].snapshot(c["tenant"])
    live = PersonnelApplication(c, "p6-transfer-" + outcome)
    try:
        await live.start_api()
        live.start_worker()
        effective = (datetime.now(ZoneInfo("Asia/Shanghai")) - timedelta(minutes=1)).strftime(
            "%Y-%m-%dT%H:%M"
        )
        submitted = await live.page("submit", effective=effective, mode="role_change")
        pid = submitted["submission"]["id"]
        await live.page("confirm", "hr", effective=effective)
        await live.personnel_until(pid, "waiting_receivers")
        await live.page("assign", "hr", recipientCount=1, receiver="lead-ticket")
        await live.page("accept", "lead", recipientCount=1)
        await live.page("department", "lead", side="source")
        await live.page("department", "other", side="destination")
        await live.page("review", "lead")
        row = await live.personnel_until(pid, "waiting_manager")
        execution_id = row["execution"]["id"]
        live.request_ids.append(execution_id)
        await live.browser("approve", "lead", execution_id)
        await live.until(execution_id, "awaiting_approval", "access", actor="finance")
        await live.browser("approve", "security", execution_id)
        await live.until(execution_id, "awaiting_approval", "new_access", actor="finance")
        if outcome == "success":
            live.stop(live.worker)
            await live.browser(
                "approve",
                "back_emp",
                execution_id,
                gateText="目标部门新增权限确认",
                bodyText="转岗调权",
            )
            marker = live.output / "new-grant-committed-before-journal"
            settings = c["holder"][0]
            config = settings.model_dump(mode="json", exclude={"planning_providers"})
            for field in (
                "execution_encryption_key",
                "provider_grant_secret",
                "provider_service_identity",
            ):
                config[field] = getattr(settings, field).get_secret_value()
            with (live.output / "grant-crash-worker.log").open("ab") as stream:
                crashed = await asyncio.to_thread(
                    subprocess.Popen,
                    [sys.executable, "-m", "tests.mcp_worker_process", "crash", str(marker)],
                    cwd=ROOT,
                    env={
                        **live.env,
                        "CASEFLOW_MCP_SETTINGS": json.dumps(config),
                        "CASEFLOW_MCP_REQUEST_ID": execution_id,
                        "CASEFLOW_MCP_PAUSE_OPERATION": "code.grant_member",
                    },
                    stdout=stream,
                    stderr=stream,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
            live.processes.append(crashed)
            deadline = time.monotonic() + 80
            while not marker.exists() and time.monotonic() < deadline:
                assert crashed.poll() is None, f"worker exited before commit: {live.output}"
                await asyncio.sleep(0.1)
            assert marker.exists(), f"actual MCP grant commit not reached: {live.output}"
            async with c["service"].connection() as conn:
                original_gate = await (
                    await conn.execute(
                        "SELECT md5(credential) AS credential_digest,issued_at,expires_at "
                        "FROM approval_gates WHERE request_id=%s AND gate_id='new_access'",
                        (execution_id,),
                    )
                ).fetchone()
                journal = await (
                    await conn.execute(
                        "SELECT journal FROM execution_runs WHERE request_id=%s",
                        (execution_id,),
                    )
                ).fetchone()
            assert not any(
                s["step_id"] == "role_grant" and s["status"] == "succeeded"
                for s in journal["journal"]["steps"]
            )
            live.stop(crashed)
            assert crashed.returncode != 0
            live.start_worker("worker-after-grant-commit")
            await live.until(execution_id, "succeeded", actor="emp")
            async with c["service"].connection() as conn:
                resumed_gate = await (
                    await conn.execute(
                        "SELECT md5(credential) AS credential_digest,issued_at,expires_at "
                        "FROM approval_gates WHERE request_id=%s AND gate_id='new_access'",
                        (execution_id,),
                    )
                ).fetchone()
                grants = await (
                    await conn.execute(
                        "SELECT source_receipt_key FROM onboarding_temporary_grants "
                        "WHERE request_id=%s",
                        (execution_id,),
                    )
                ).fetchall()
            assert resumed_gate == original_gate and len(grants) == 1
            row = await live.personnel_until(pid, "completed")
            await live.page("observe", "other", expectedText="办理完成", refresh=True)
            state = c["store"].snapshot(c["tenant"])
            assert permanent in state["members"]
            assert (
                len(
                    [
                        m
                        for m in state["members"].values()
                        if m["repo_id"] == repo_id and m["user_id"] == grant["external_account_id"]
                    ]
                )
                == 1
            )
        else:
            await live.browser("reject", "back_emp", execution_id)
            await live.until(execution_id, "rejected", actor="finance")
            await live.personnel_until(pid, "partial_complete")
            report = await live.page("recovery", "finance")
            recovery_id = report["recovery"]["execution_id"]
            assert recovery_id, report
            live.request_ids.append(recovery_id)
            await live.browser("approve", "security", recovery_id)
            await live.until(recovery_id, "succeeded", actor="finance")
            row = await live.personnel_until(pid, "recovery_completed")
            await live.page("observe", "emp", expectedText="原岗位差异已恢复", refresh=True)
            assert c["store"].snapshot(c["tenant"]) == before
        async with c["service"].connection() as conn:
            effects = await (
                await conn.execute(
                    "SELECT receipt_key,operation FROM mockcorp_asset_effects "
                    "WHERE request_id=ANY(%s)",
                    (live.request_ids,),
                )
            ).fetchall()
            person = await (
                await conn.execute(
                    "SELECT department_id,manager_id FROM org_members WHERE tenant=%s AND id='emp'",
                    (c["tenant"],),
                )
            ).fetchone()
        assert len(effects) == (3 if outcome == "success" else 4), effects
        assert person["department_id"] == ("back" if outcome == "success" else "front")
        live.report(
            {
                "result": "passed",
                "outcome": outcome,
                "personnel_id": pid,
                "execution_ids": live.request_ids,
                "receipts": effects,
                "directory": person,
                "transport": "actual Edge + HTTP API + PostgreSQL + OPA + worker + MCP",
                "new_grant_worker_restart": (
                    {
                        "terminated_pid": crashed.pid,
                        "restarted_pid": live.worker.pid,
                        "terminated_exit_code": crashed.returncode,
                        "same_credential_and_expiry": resumed_gate == original_gate,
                        "grant_receipt": grants[0]["source_receipt_key"],
                    }
                    if outcome == "success"
                    else None
                ),
            }
        )
    finally:
        await live.close()
