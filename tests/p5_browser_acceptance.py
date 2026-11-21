"""Actual Edge page, API process, worker process, PostgreSQL, OPA and MCP.

The identities and initial resources are synthetic MockCorp fixtures. No browser
routes, tool results, or supplier effects are mocked. Run through
``python -m scripts.verify_integration tests/p5_browser_acceptance.py -q``.
"""

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from apps.mockcorp.models import MockSettings
from apps.mockcorp.service import MockCorp
from redis import Redis

from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p5_onboarding_integration import prepare_person, prepare_template
from tests.test_p5_onboarding_rollback_integration import (
    enable_rollback_authority,
    verify_absent_system_accounts,
)

pytestmark = pytest.mark.integration
__all__ = ["closed", "opa_server"]
ROOT = Path(__file__).resolve().parents[1]


class LiveApplication:
    def __init__(self, c, name):
        self.c = c
        self.output = ROOT / "tmp" / "p5-browser" / f"{name}-{uuid4().hex[:10]}"
        self.output.mkdir(parents=True)
        self.queue = "caseflow:verify-p5-browser:" + uuid4().hex
        config = c["holder"][0]
        self.redis = Redis.from_url(config.redis_url)
        self.redis.ping()
        self.processes = []
        self.request_ids = []
        self.browser_count = 0
        self.env = {
            **os.environ,
            "DATABASE_URL": config.database_url,
            "REDIS_URL": config.redis_url,
            "OPA_URL": config.opa_url,
            "MOCKCORP_TRANSPORT": "mcp_stdio",
            "EXECUTION_ENCRYPTION_KEY": config.execution_encryption_key.get_secret_value(),
            "PROVIDER_SERVICE_IDENTITY": config.provider_service_identity.get_secret_value(),
            "PROVIDER_GRANT_SECRET": config.provider_grant_secret.get_secret_value(),
            "AUTH_CREDENTIALS": json.dumps(
                [value.model_dump(mode="json") for value in config.auth_credentials]
            ),
            "PLANNING_PROVIDERS": "[]",
            "ENV": "test",
            "OBSERVATION_ENABLED": "false",
            "PYTHONUTF8": "1",
        }
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.client = httpx.AsyncClient(base_url=self.url, timeout=40, trust_env=False)

    def spawn(self, label, code):
        log = self.output / f"{label}.log"
        with log.open("ab") as stream:
            process = subprocess.Popen(
                [sys.executable, "-c", code],
                cwd=ROOT,
                env=self.env,
                stdout=stream,
                stderr=stream,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        self.processes.append(process)
        return process

    async def start_api(self, label="api"):
        assert (ROOT / "apps/web/dist/index.html").is_file(), "build actual UI first"
        self.api = self.spawn(
            label,
            "import asyncio,sys,uvicorn; "
            "factory=asyncio.SelectorEventLoop if sys.platform=='win32' "
            "else asyncio.new_event_loop; "
            "server=uvicorn.Server(uvicorn.Config('apps.api.main:app',"
            f"host='127.0.0.1',port={self.port},loop='asyncio',log_level='info')); "
            "runner=asyncio.Runner(loop_factory=factory); runner.run(server.serve())",
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            assert self.api.poll() is None, f"API exited; inspect {self.output}"
            try:
                response = await self.client.get("/healthz")
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.1)
        raise AssertionError(f"API startup timeout; inspect {self.output}")

    def start_worker(self, label="worker"):
        self.worker = self.spawn(
            label,
            "import asyncio,logging,sys; from core.jobs import worker; "
            f"worker.QUEUE={self.queue!r}; logging.basicConfig(level=logging.INFO); "
            "factory=asyncio.SelectorEventLoop if sys.platform=='win32' "
            "else asyncio.new_event_loop; "
            "runner=asyncio.Runner(loop_factory=factory); runner.run(worker.main())",
        )

    @staticmethod
    def stop(process):
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)

    async def browser(self, action, actor="emp", request_id=None, **kwargs):
        output = self.output / f"{self.browser_count:02d}-browser-{action}-{actor}"
        self.browser_count += 1
        config = {
            "baseUrl": self.url,
            "output": str(output),
            "action": action,
            "actor": actor,
            "requestId": request_id,
            **kwargs,
        }
        browser_temp = self.output / "browser-runtime"
        browser_temp.mkdir(exist_ok=True)
        node = shutil.which("node")
        assert node, "Node and installed frontend Playwright dependencies required"
        result = await asyncio.to_thread(
            subprocess.run,
            [node, str(ROOT / "scripts/p5_browser_acceptance.mjs")],
            env={
                **self.env,
                "CASEFLOW_P5_BROWSER": json.dumps(config),
                "TMP": str(browser_temp),
                "TEMP": str(browser_temp),
            },
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=100,
        )
        assert result.returncode == 0, f"{result.stderr}\nBrowser evidence: {output}"
        report = json.loads((output / "browser.json").read_text(encoding="utf-8"))
        assert report["result"] == "passed", report
        return report

    async def until(self, request_id, status, gate=None, actor="emp"):
        deadline = time.monotonic() + 80
        last = None
        while time.monotonic() < deadline:
            assert self.worker.poll() is None, f"worker exited; inspect {self.output}"
            response = await self.client.get(
                f"/v1/approval-requests/{request_id}", headers=auth(actor)
            )
            assert response.status_code == 200, response.text
            last = response.json()
            if last["status"] == status and (gate is None or last["current_gate"] == gate):
                return last
            await asyncio.sleep(0.25)
        raise AssertionError(f"worker progress timeout; {last}; logs: {self.output}")

    async def close(self):
        await self.client.aclose()
        for process in self.processes:
            self.stop(process)
        self.redis.delete(self.queue, self.queue + ":health-check")
        for request_id in self.request_ids:
            for key in self.redis.scan_iter(match=f"*{request_id}*"):
                self.redis.delete(key)
        self.redis.close()

    def report(self, body):
        (self.output / "verification.json").write_text(
            json.dumps(body, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"Real P5 browser evidence: {self.output}", flush=True)


async def test_real_page_two_gate_auto_execution_survives_service_restart(closed):
    c = closed
    enable_rollback_authority(c)
    await prepare_template(c, permission="write")
    await prepare_person(c, "emp", username="p5_page_success")
    live = LiveApplication(c, "success")
    try:
        await live.start_api()
        live.start_worker()
        submitted = await live.browser("submit", mode="form", useMemory=True)
        row = submitted["submission"]
        live.request_ids.append(row["id"])
        assert submitted["submittedInput"]["target_person_ids"] == ["emp"]
        assert submitted["submittedInput"]["facts"] == {}
        assert submitted["submittedInput"]["memory"] == {
            "session_id": submitted["memorySession"]["id"],
            "session_version": submitted["memorySession"]["version"],
            "use_preferences": True,
            "use_organization": False,
        }
        assert row["current_gate"] == "foundation" and row["candidate_ids"] == ["lead"]
        assert not c["store"].snapshot(c["tenant"])["users"]
        other = await live.client.get(f"/v1/approval-requests/{row['id']}", headers=auth("other"))
        assert other.status_code in {403, 404}
        await live.browser("approve", "lead", row["id"])
        waiting = await live.until(row["id"], "awaiting_approval", "access")
        state = c["store"].snapshot(c["tenant"])
        assert len(state["users"]) == len(state["mailboxes"]) == len(state["tickets"]) == 1
        assert not state["members"], "second gate must have zero membership effects"
        await live.browser("observe", request_id=row["id"], gateText="访问权限确认")
        original_pids = [live.api.pid, live.worker.pid]
        live.stop(live.worker)
        live.stop(live.api)
        await live.start_api("api-restarted")
        live.start_worker("worker-restarted")
        assert original_pids != [live.api.pid, live.worker.pid]
        await live.browser("observe", request_id=row["id"], gateText="访问权限确认")
        await live.browser("approve", "security", row["id"])
        final = await live.until(row["id"], "succeeded")
        await live.browser("observe", request_id=row["id"], statusText="已完成")
        state = c["store"].snapshot(c["tenant"])
        assert len(state["users"]) == len(state["mailboxes"]) == 1
        assert len(state["tickets"]) == len(state["members"]) == 1
        keys = [step["key"] for step in final["execution"]["steps"]]
        async with c["service"].connection() as conn:
            receipts = await (
                await conn.execute(
                    "SELECT key FROM mockcorp_receipts WHERE tenant=%s AND key=ANY(%s)",
                    (c["tenant"], keys),
                )
            ).fetchall()
            grants = await (
                await conn.execute(
                    "SELECT person_id,source_receipt_key,authority_actor,expires_at "
                    "FROM onboarding_temporary_grants WHERE request_id=%s",
                    (row["id"],),
                )
            ).fetchall()
        assert len(receipts) == 4 and len(set(keys)) == 4
        assert len(grants) == 1 and grants[0]["person_id"] == "emp"
        assert grants[0]["authority_actor"] == "security"
        events = await live.client.get(
            f"/v1/approval-requests/{row['id']}/events", headers=auth("emp")
        )
        assert events.status_code == 200 and events.json()["items"]
        denied = await live.client.get(
            f"/v1/approval-requests/{row['id']}/events", headers=auth("other")
        )
        assert denied.status_code in {403, 404}
        live.report(
            {
                "result": "passed",
                "request_id": row["id"],
                "before_restart_pids": original_pids,
                "after_restart_pids": [live.api.pid, live.worker.pid],
                "second_stage_effects_before_approval": sum(
                    step["status"] == "succeeded" and step["operation"] == "code.invite_member"
                    for step in waiting["execution"]["steps"]
                ),
                "successful_receipts": len(receipts),
                "temporary_grants": len(grants),
                "nonempty_memory_preserved": True,
                "events": len(events.json()["items"]),
                "transport": "real HTTP page/API + OPA + PostgreSQL + worker + MCP stdio",
            }
        )
    finally:
        await live.close()


async def test_real_page_failure_keeps_effects_and_independent_rollback_is_receipt_bounded(closed):
    c = closed
    enable_rollback_authority(c)
    await prepare_template(c)
    await prepare_person(c, "emp", username="p5_page_failure")
    live = LiveApplication(c, "failure")
    try:
        await live.start_api()
        live.start_worker()
        submitted = await live.browser("submit", mode="conversation")
        row = submitted["submission"]
        live.request_ids.append(row["id"])
        # Controlled synthetic external activity occurs after the actual UI preview.
        supplier = MockCorp(c["store"], MockSettings(_env_file=None, code_seat_limit=1000))
        unrelated = []
        for index in range(1):
            user = supplier.execute(
                c["tenant"],
                "identity.create_user",
                {"username": f"page_preexisting_{index}", "display_name": f"Existing {index}"},
                key=f"page-seed-user-{index}",
                actor="seed:isolated-test",
            )
            assert user.status == 201
            uid = user.body["result"]["id"]
            mailbox = supplier.execute(
                c["tenant"],
                "identity.create_mailbox",
                {"user_id": uid, "email": "p5_page_failure@example.com"},
                key=f"page-seed-mailbox-{index}",
                actor="seed:isolated-test",
            )
            assert mailbox.status == 201
            unrelated.append(uid)
        await live.browser("approve", "lead", row["id"])
        failed = await live.until(row["id"], "blocked")
        assert sum(step["status"] == "succeeded" for step in failed["execution"]["steps"]) == 1
        assert any(
            step["step_id"] == "p1_mail" and step["status"] != "succeeded"
            for step in failed["execution"]["steps"]
        )
        oplog = c["store"].oplog(c["tenant"], limit=500)["items"]
        assert any(
            item["operation"] == "identity.create_mailbox"
            and item["error_code"] == "mailboxes_already_exists"
            for item in oplog
        ), oplog
        uid = next(
            step["result"]["id"]
            for step in failed["execution"]["steps"]
            if step["step_id"] == "p1_user"
        )
        before = c["store"].snapshot(c["tenant"])
        assert before["users"][uid]["active"] and not before["tickets"]
        await live.browser(
            "observe",
            request_id=row["id"],
            statusText="申请被拦截",
            bodyText="尚未确认撤销的成功步骤：p1_user",
        )
        await verify_absent_system_accounts(c)
        prepared_response = await live.client.post(
            f"/v1/onboarding/requests/{row['id']}/rollback/prepare",
            headers=auth("security"),
            json={},
        )
        assert prepared_response.status_code == 200, prepared_response.text
        prepared = prepared_response.json()
        assert prepared["status"] == "awaiting_independent_confirmation", prepared
        response = await live.client.post(
            "/v1/access-lifecycle/requests",
            headers={**auth("security"), "Idempotency-Key": str(uuid4())},
            json={
                **prepared["request"],
                "auto_execute": True,
                "confirmed_plan_digest": prepared["preview"]["confirmation_digest"],
                "auto_confirmation": prepared["preview"]["auto_confirmation"],
            },
        )
        assert response.status_code == 200, response.text
        reverse = response.json()
        live.request_ids.append(reverse["id"])
        assert reverse["current_gate"] == "identity" and reverse["id"] != row["id"]
        await live.browser("approve", "hr", reverse["id"])
        rollback = await live.until(reverse["id"], "succeeded", actor="security")
        await live.browser("observe", "security", reverse["id"], statusText="已完成")
        await live.browser(
            "observe",
            request_id=row["id"],
            statusText="申请被拦截",
            bodyText="回滚已完成",
        )
        source_response = await live.client.get(
            f"/v1/approval-requests/{row['id']}", headers=auth("emp")
        )
        assert source_response.status_code == 200, source_response.text
        source = source_response.json()
        assert source["status"] == "blocked"
        assert source["execution"] == failed["execution"]
        related = next(
            item for item in source["related_rollbacks"] if item["request_id"] == reverse["id"]
        )
        assert related["status"] == "succeeded"
        assert len(related["confirmed_steps"]) == 1
        assert related["confirmed_steps"][0]["operation"] == "identity.soft_disable"
        assert related["confirmed_steps"][0]["receipt_key"]
        source_events = await live.client.get(
            f"/v1/approval-requests/{row['id']}/events", headers=auth("emp")
        )
        assert source_events.status_code == 200, source_events.text
        assert any(
            event["status"] == "rollback_completed"
            and event["summary"]["rollback_request_id"] == reverse["id"]
            for event in source_events.json()["items"]
        )
        after = c["store"].snapshot(c["tenant"])
        assert not after["users"][uid]["active"]
        assert after["mailboxes"] == before["mailboxes"]
        assert after["members"] == before["members"]
        assert all(after["users"][item] == before["users"][item] for item in unrelated)
        assert after["balance_cents"] == before["balance_cents"]
        assert after["tickets"] == before["tickets"]
        assert len(rollback["execution"]["steps"]) == 1
        key = rollback["execution"]["steps"][0]["key"]
        async with c["service"].connection() as conn:
            receipt = await (
                await conn.execute(
                    "SELECT response FROM mockcorp_receipts WHERE tenant=%s AND key=%s",
                    (c["tenant"], key),
                )
            ).fetchone()
            effects = await (
                await conn.execute(
                    "SELECT operation FROM mockcorp_asset_effects "
                    "WHERE tenant=%s AND receipt_key=%s",
                    (c["tenant"], key),
                )
            ).fetchall()
        assert receipt["response"]["operation"] == "identity.soft_disable"
        assert [value["operation"] for value in effects] == ["identity.soft_disable"]
        live.report(
            {
                "result": "passed",
                "source_request": row["id"],
                "rollback_request": reverse["id"],
                "failed_code": "mailboxes_already_exists",
                "source_successful_effects": 1,
                "rollback_receipts": 1,
                "retained_unrelated_users": len(unrelated),
                "forward_source_still_blocked": True,
                "source_page_confirms_rollback": True,
                "transport": "real HTTP page/API + OPA + PostgreSQL + worker + MCP stdio",
            }
        )
    finally:
        await live.close()


async def test_real_page_hr_delegate_is_visible_to_target_employee(closed):
    """A delegated HR request is readable by the target employee in their scope."""
    c = closed
    await prepare_template(c)
    await prepare_person(c, "emp", username="p5_page_delegated")
    live = LiveApplication(c, "delegated")
    try:
        await live.start_api()
        submitted = await live.browser("submit", actor="hr", mode="form")
        row = submitted["submission"]
        live.request_ids.append(row["id"])
        assert row["requester"] == "hr"
        employee = await live.browser(
            "observe",
            actor="emp",
            request_id=row["id"],
            gateText="基础资源确认",
            bodyText="HR",
        )
        assert employee["result"] == "passed"
        forbidden = await live.client.get(
            f"/v1/approval-requests/{row['id']}", headers=auth("other")
        )
        assert forbidden.status_code in {403, 404}
        live.report(
            {
                "result": "passed",
                "request_id": row["id"],
                "requester": "hr",
                "target_employee": "emp",
                "employee_can_read": True,
                "cross_department_denied": forbidden.status_code,
                "transport": "real HTTP page/API + PostgreSQL + OPA",
            }
        )
    finally:
        await live.close()
