"""Real D6 model pages: persisted candidate -> proposal -> explicit confirmation -> P6 worker."""

import asyncio
import json
import os
import shutil
import socket
import subprocess
from datetime import UTC, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
import pytest
from apps.api.settings import Settings
from fastapi.encoders import jsonable_encoder
from scripts.d6_budget import BUDGET_ID, BUDGET_USD, ROUND_USD, budget

from tests.d6_business_support import receipts
from tests.p5_browser_acceptance import ROOT
from tests.p6_browser_acceptance import PersonnelApplication
from tests.test_asset_inventory_integration import assets, closed, opa_server
from tests.test_d6_personnel_integration import goal, setup
from tests.test_p0_p1_http_closure import auth

__all__ = ["assets", "closed", "opa_server"]
pytestmark = pytest.mark.integration


async def personnel_audit(c):
    """Read actual isolated rows, including the last state if a bounded wait fails."""
    async with c["service"].connection() as conn:
        result = {}
        for name, sql in (
            ("identity", "SELECT * FROM org_members WHERE tenant=%s AND id='emp'"),
            ("hr", "SELECT * FROM hr_personnel_records WHERE tenant=%s AND person_id='emp'"),
            (
                "scopes",
                "SELECT * FROM personnel_resource_scopes WHERE tenant=%s "
                "AND person_id='emp' ORDER BY system,resource_id",
            ),
            (
                "grants",
                "SELECT * FROM onboarding_temporary_grants WHERE tenant=%s "
                "AND person_id='emp' ORDER BY id",
            ),
            (
                "requests",
                "SELECT * FROM personnel_requests WHERE tenant=%s "
                "AND person_id='emp' ORDER BY created_at,id",
            ),
            (
                "receipts",
                "SELECT e.operation,e.resource_id,e.request_id,e.receipt_key,r.status_code "
                "FROM mockcorp_asset_effects e LEFT JOIN mockcorp_receipts r "
                "ON r.tenant=e.tenant AND r.key=e.receipt_key "
                "WHERE e.tenant=%s ORDER BY e.receipt_key",
            ),
        ):
            result[name] = await (await conn.execute(sql, (c["tenant"],))).fetchall()
        return result


class ModelApplication(PersonnelApplication):
    def __init__(self, c, name):
        super().__init__(c, name)
        providers = []
        for provider in Settings().planning_providers:
            value = provider.model_dump(mode="json")
            value["api_key"] = provider.api_key.get_secret_value()
            providers.append(value)
        self.env.update(
            PLANNING_PROVIDERS=json.dumps(providers),
            ASSISTANT_MODEL_ENABLED="true",
            ASSISTANT_BUDGET_ID=BUDGET_ID,
            ASSISTANT_BUDGET_USD=str(BUDGET_USD),
            ASSISTANT_ROUND_USD=str(ROUND_USD),
            CASEFLOW_D6_API_PORT=str(self.port),
            MOCKCORP_PROVIDER_GRANT_SECRET=c["holder"][0].provider_grant_secret.get_secret_value(),
        )
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.supplier_port = sock.getsockname()[1]
        self.env.update(
            MOCKCORP_URL=f"http://127.0.0.1:{self.supplier_port}",
            MOCKCORP_TRANSPORT="http",
            MOCKCORP_CODE_SEAT_LIMIT="1000",
        )

    async def start_supplier(self):
        self.supplier = super().spawn(
            "supplier",
            "import uvicorn; uvicorn.run('apps.mockcorp.main:app',"
            f"host='127.0.0.1',port={self.supplier_port},log_level='info')",
        )
        for _ in range(100):
            assert self.supplier.poll() is None, self.output
            try:
                response = await self.client.get(self.env["MOCKCORP_URL"] + "/healthz")
                if response.status_code == 200:
                    return
            except httpx.ConnectError:
                pass
            await asyncio.sleep(0.1)
        raise AssertionError(f"supplier startup failed: {self.output}")

    def spawn(self, label, code):
        if label.startswith("api"):
            code = (
                "import runpy; runpy.run_module('tests.d6_model_api_process',run_name='__main__')"
            )
        if label.startswith("worker"):
            code = "import os; os.environ['MOCKCORP_TRANSPORT']='mcp_stdio'; " + code
        return super().spawn(label, code)

    async def assistant(self, action, **kwargs):
        output = self.output / f"d6-{self.browser_count:02}-{action}"
        self.browser_count += 1
        config = dict(
            baseUrl=self.url,
            output=str(output),
            action=action,
            actor="hr",
            expectedMode="test_model"
            if os.environ.get("CASEFLOW_D6_SCRIPTED_MODEL") == "yes"
            else "model",
            **kwargs,
        )
        runtime = self.output / "browser-runtime"
        runtime.mkdir(exist_ok=True)
        result = await asyncio.to_thread(
            subprocess.run,
            [shutil.which("node"), str(ROOT / "scripts/d6_browser_acceptance.mjs")],
            env={
                **self.env,
                "CASEFLOW_D6_BROWSER": json.dumps(config),
                "TMP": str(runtime),
                "TEMP": str(runtime),
            },
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=110,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        (output / "stdout.log").write_text(result.stdout, encoding="utf-8")
        (output / "stderr.log").write_text(result.stderr, encoding="utf-8")
        assert result.returncode == 0, f"{result.stderr}\nEvidence: {output}"
        return json.loads((output / "network-and-result.json").read_text(encoding="utf-8"))

    def report(self, body):
        def redact(v):
            if isinstance(v, dict):
                return {
                    k: "<opaque omitted>"
                    if k in {"confirmation", "auto_confirmation"} and isinstance(x, str)
                    else redact(x)
                    for k, x in v.items()
                }
            if isinstance(v, list):
                return [redact(x) for x in v]
            return v

        super().report(jsonable_encoder(redact(body)))


@pytest.mark.parametrize("operation", ["offboarding", "role_change", "temporary_access"])
async def test_real_model_personnel_browser(closed, operation):
    assert os.environ.get("CASEFLOW_D6_SMOKE_APPROVED") == "yes"
    budget().update(claim=True)
    c = closed
    await setup(c, "role_change")
    live = ModelApplication(c, "d6-model-" + operation)
    stages, audits, result, prepared, final = {}, {}, None, None, None
    try:
        await live.start_supplier()
        await live.start_api()
        live.start_worker()
        stages["before_model"] = c["store"].snapshot(c["tenant"])
        audits["before_model"] = await personnel_audit(c)
        text = goal(operation).replace("10分钟后", "4分钟后")
        suggested = await live.assistant("suggest", operation=operation, goal=text)
        result = suggested["model_run"]
        live.report(dict(result="model_observed", operation=operation, model_run=result))
        expected_mode = (
            "test_model" if os.environ.get("CASEFLOW_D6_SCRIPTED_MODEL") == "yes" else "model"
        )
        assert result["mode"] == expected_mode and result["status"] == "completed"
        assert result["usage"]["known"] and 1 <= result["usage"]["model_calls"] <= 3
        assert Decimal(result["usage"]["reserved_usd"]) <= Decimal(".06")
        assert all(r["protocol"] == "validated" for r in result["result"]["model_responses"])
        draft = result["result"]["decision"]["personnel_draft"]
        assert draft["operation"] == operation
        prepared = await live.assistant(
            "prepare", hash=suggested["hash"], modelTurn=result["turn_key"]
        )
        assert prepared["draft"]["request"] == draft["request"]
        stages["before_confirmation"] = c["store"].snapshot(c["tenant"])
        assert stages["before_confirmation"] == stages["before_model"]
        submitted = await live.assistant(
            "submit",
            hash=suggested["hash"],
            mobile=True,
            repeatSubmit=operation != "offboarding",
        )
        pid = submitted["submission"]["id"]
        assert c["store"].snapshot(c["tenant"]) == stages["before_model"]
        effective = datetime.fromisoformat(draft["request"]["proposed_effective_at"]).astimezone(
            ZoneInfo("Asia/Shanghai")
        )
        # Original HR explicitly confirms the already displayed server-interpreted instant.
        await live.page("confirm", "hr", effective=effective.strftime("%Y-%m-%dT%H:%M"))
        suggested_receivers = draft["request"].get("suggested_recipients", [])
        row = await live.personnel_until(
            pid, "waiting_receivers" if suggested_receivers else "waiting_handover_review"
        )
        if suggested_receivers:
            assert len(suggested_receivers) == 1, suggested_receivers
            receiver = suggested_receivers[0]
            await live.page("assign", "hr", recipientCount=1, receiver=receiver["account_id"])
            await live.page("accept", receiver["person_id"], recipientCount=1)
        if operation != "offboarding":
            await live.page("department", "lead", side="source")
            await live.page("department", "other", side="destination")
        await live.page("review", "lead")
        row = await live.personnel_until(
            pid, "waiting_approval" if operation == "temporary_access" else "waiting_manager"
        )
        eid = row["execution"]["id"]
        live.request_ids.append(eid)
        if operation == "temporary_access":
            # Additions-only plans have the original new_access gate after department review.
            await live.until(eid, "awaiting_approval", "new_access", actor="hr")
        else:
            await live.browser("approve", "lead", eid)
            await live.until(eid, "awaiting_approval", "access", actor="hr")
        # Model offline after proposal must not block the confirmed original business.
        old = [live.api.pid, live.worker.pid]
        live.stop(live.worker)
        live.stop(live.api)
        live.env.update(ASSISTANT_MODEL_ENABLED="false", PLANNING_PROVIDERS="[]")
        await live.start_api("api-restarted")
        live.start_worker("worker-restarted")
        stages["after_restart"] = c["store"].snapshot(c["tenant"])
        await live.assistant(
            "observe", hash=suggested["hash"], pid=pid, modelTurn=result["turn_key"]
        )
        if operation != "temporary_access":
            await live.browser("approve", "security", eid)
        if operation == "offboarding":
            await live.until(eid, "awaiting_approval", "identity", actor="hr")
            await live.browser("approve", "limited", eid)
        else:
            await live.until(eid, "awaiting_approval", "new_access", actor="hr")
            stages["before_new_access_approval"] = c["store"].snapshot(c["tenant"])
            target_repo = c["d6_source"][3]
            assert not any(
                m["user_id"] == c["d6_source"][1]["external_account_id"]
                and m["repo_id"] == target_repo
                for m in stages["before_new_access_approval"]["members"].values()
            )
            await live.browser(
                "approve", "back_emp", eid, gateText="目标部门新增权限确认", bodyText="转岗调权"
            )
        final = await live.until(eid, "succeeded", actor="hr")
        row = await live.personnel_until(pid, "completed")
        stages["after_execution"] = state = c["store"].snapshot(c["tenant"])
        audits["after_execution"] = await personnel_audit(c)
        _, source, permanent, target_repo = c["d6_source"]
        uid = source["external_account_id"]
        if operation == "offboarding":
            assert not state["users"][uid]["active"]
            assert all(m["user_id"] != uid for m in state["members"].values())
            assert all(
                t["assignee_id"] != uid
                for t in state["tickets"].values()
                if t["status"] != "closed"
            )
        else:
            assert state["users"][uid]["active"] and permanent in state["members"]
            additions = [
                mid
                for mid, m in state["members"].items()
                if m["user_id"] == uid and m["repo_id"] == target_repo
            ]
            assert len(additions) == 1
            for mid, m in stages["before_model"]["members"].items():
                if operation == "temporary_access" or m["repo_id"] == c["unrelated_repo"]:
                    assert state["members"].get(mid) == m
            if operation == "role_change":
                assert all(
                    m["repo_id"] != c["refs"]["front", "repo_id"] or m["user_id"] != uid
                    for m in state["members"].values()
                )
        evidence = await receipts(c, eid)
        grants, expiry, expiry_receipts, grants_after_expiry = [], None, [], []
        async with c["service"].connection() as conn:
            grants = await (
                await conn.execute(
                    "SELECT * FROM onboarding_temporary_grants WHERE request_id=%s", (eid,)
                )
            ).fetchall()
        if operation == "temporary_access":
            assert len(grants) == 1
            grant = grants[0]
            assert grant["expires_at"] == datetime.fromisoformat(
                draft["request"]["access_expires_at"]
            )
            authorized = await live.client.post(
                f"/v1/personnel/temporary-grants/{grant['id']}/expiry-authorization",
                headers=auth("security"),
                json=dict(expected_version=grant["grant_version"]),
            )
            assert authorized.status_code == 200, authorized.text
            # Real wall-clock elapse; no DB time/status edits, worker scans its original due queue.
            deadline = grant["expires_at"].timestamp() + 90
            while datetime.now(UTC).timestamp() < deadline:
                async with c["service"].connection() as conn:
                    current = await (
                        await conn.execute(
                            "SELECT status FROM onboarding_temporary_grants WHERE id=%s",
                            (grant["id"],),
                        )
                    ).fetchone()
                if current["status"] == "expired":
                    break
                await asyncio.sleep(1)
            assert current["status"] == "expired", current
            after = c["store"].snapshot(c["tenant"])
            assert additions[0] not in after["members"]
            assert all(
                after["members"].get(mid) == m
                for mid, m in stages["before_model"]["members"].items()
            )
            assert after["users"] == state["users"] and after["tickets"] == state["tickets"]
            async with c["service"].connection() as conn:
                expiry = await (
                    await conn.execute(
                        "SELECT * FROM personnel_requests WHERE id=(SELECT expiry_request_id "
                        "FROM onboarding_temporary_grants WHERE id=%s)",
                        (grant["id"],),
                    )
                ).fetchall()
            stages["after_expiry"] = after
            assert len(expiry) == 1, expiry
            # Supplier grant expiry commits before the original worker projects completion.
            await live.personnel_until(expiry[0]["id"], "completed")
            async with c["service"].connection() as conn:
                expiry = await (
                    await conn.execute(
                        "SELECT * FROM personnel_requests WHERE id=%s", (expiry[0]["id"],)
                    )
                ).fetchall()
                grants_after_expiry = await (
                    await conn.execute(
                        "SELECT * FROM onboarding_temporary_grants WHERE id=%s", (grant["id"],)
                    )
                ).fetchall()
            assert len(expiry) == 1 and expiry[0]["status"] == "completed", expiry
            assert len(grants_after_expiry) == 1 and grants_after_expiry[0]["status"] == "expired"
            expiry_eid = expiry[0]["execution_id"]
            expiry_receipts = await receipts(c, expiry_eid)
            assert len(expiry_receipts) == 1
            await c["jobs"].run(expiry_eid)
            assert await receipts(c, expiry_eid) == expiry_receipts
            assert c["store"].snapshot(c["tenant"]) == after
            audits["after_expiry"] = await personnel_audit(c)
            assert expiry_receipts[0]["operation"] == "code.revoke_member"
            assert expiry_receipts[0]["resource_id"] == "membership:" + additions[0]
        if operation != "offboarding":
            assert len(grants) == 1 and grants[0]["authority_actor"] == "back_emp"
            assert grants[0]["member_binding"]["member_id"] == additions[0]
            assert grants[0]["source_receipt_key"] in {
                e["receipt_key"] for e in evidence if e["operation"] == "code.grant_member"
            }
            for stage in ("after_execution", "after_expiry"):
                if stage not in audits:
                    continue
                audit = audits[stage]
                assert audit["identity"][0]["department_id"] == (
                    "front" if operation == "temporary_access" else "back"
                )
                assert audit["hr"][0]["job_role"] == (
                    "engineer" if operation == "temporary_access" else "destination_engineer"
                )
                original_grants = {g["id"]: g for g in audits["before_model"]["grants"]}
                current_grants = {g["id"]: g for g in audit["grants"]}
                for grant_id, original in original_grants.items():
                    revoked = any(
                        e["operation"] == "code.revoke_member"
                        and e["resource_id"] == "membership:" + mid
                        and m["repo_id"] == original["resource_id"]
                        and m["user_id"] == original["external_account_id"]
                        for e in evidence
                        for mid, m in stages["before_model"]["members"].items()
                    )
                    expected = {**original, "status": "revoked"} if revoked else original
                    assert current_grants[grant_id] == expected
            if operation == "temporary_access":
                original_scopes = audits["before_model"]["scopes"]
                assert all(s in audits["after_execution"]["scopes"] for s in original_scopes)
                new_scopes = [
                    s for s in audits["after_execution"]["scopes"] if s not in original_scopes
                ]
                assert len(new_scopes) == 1
                assert new_scopes[0]["resource_id"] == target_repo
                assert new_scopes[0]["source_request_id"] == eid
            else:
                scope_ids = {s["resource_id"] for s in audits["after_execution"]["scopes"]}
                assert c["refs"]["front", "repo_id"] not in scope_ids
                assert c["unrelated_repo"] in scope_ids
                for receiver in suggested_receivers:
                    assert receiver["system"] == "ticket"
                    ticket_id = receiver["resource_id"].removeprefix("ticket:")
                    async with c["service"].connection() as conn:
                        binding = await (
                            await conn.execute(
                                "SELECT a.identity_user_id,l.person_id,l.status "
                                "FROM mockcorp_accounts a JOIN asset_account_links l "
                                "USING(tenant,system,external_id) "
                                "WHERE a.tenant=%s AND a.system=%s AND a.external_id=%s",
                                (c["tenant"], receiver["system"], receiver["account_id"]),
                            )
                        ).fetchone()
                    assert binding["person_id"] == receiver["person_id"]
                    assert binding["status"] == "confirmed"
                    assert state["tickets"][ticket_id]["assignee_id"] == binding["identity_user_id"]
                    audits.setdefault("receiver_bindings", []).append(
                        dict(
                            selected=receiver,
                            trusted_binding=binding,
                            actual=state["tickets"][ticket_id],
                        )
                    )
        await c["jobs"].run(eid)
        assert await receipts(c, eid) == evidence
        await live.page("observe", "hr", expectedText="已完成", refresh=True, mobile=True)
        live.report(
            dict(
                result="passed",
                operation=operation,
                model_run=result,
                prepared=prepared,
                personnel=row,
                final=final,
                stages=stages,
                audits=audits,
                submitted=submitted,
                receipts=evidence,
                grants=grants,
                grants_after_expiry=grants_after_expiry,
                expiry=expiry,
                expiry_receipts=expiry_receipts,
                expiry_clock="real wall clock; explicit four-minute term; no database state edits",
                restart_pids=dict(before=old, after=[live.api.pid, live.worker.pid]),
                budget=budget().update(),
                business_response_interception=False,
            )
        )
    except BaseException as exc:
        diagnostics = dict(
            worker_pid=getattr(getattr(live, "worker", None), "pid", None),
            worker_exit=getattr(live, "worker", None).poll() if hasattr(live, "worker") else None,
            worker_logs=[str(p) for p in live.output.glob("worker*.log")],
        )
        try:
            diagnostics["last_database_state"] = await personnel_audit(c)
        except Exception as audit_error:
            diagnostics["audit_error"] = type(audit_error).__name__
        live.report(
            dict(
                result="failed",
                operation=operation,
                model_run=result,
                prepared=prepared,
                final=final,
                stages=stages,
                audits=audits,
                diagnostics=diagnostics,
                error_type=type(exc).__name__,
                error=str(exc),
                budget=budget().update(),
            )
        )
        raise
    finally:
        await live.close()


async def test_real_model_protected_blocker_browser(assets):
    from tests.d6_model_smoke import protect

    c = assets
    await setup(c)
    await protect(c)
    live = ModelApplication(c, "d6-model-protected")
    before = c["store"].snapshot(c["tenant"])
    try:
        await live.start_supplier()
        await live.start_api()
        suggested = await live.assistant(
            "suggest", operation="offboarding", goal=goal("offboarding"), blocked=True
        )
        run = suggested["model_run"]
        expected_mode = (
            "test_model" if os.environ.get("CASEFLOW_D6_SCRIPTED_MODEL") == "yes" else "model"
        )
        assert run["mode"] == expected_mode and run["status"] == "completed"
        assert run["result"]["decision"]["candidate"] is None
        assert run["result"]["decision"]["blockers"]
        assert c["store"].snapshot(c["tenant"]) == before
        live.report(dict(result="passed", model_run=run, zero_business_writes=True))
    finally:
        await live.close()
