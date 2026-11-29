"""D8 real pages + local API/PG/OPA/worker/MockCorp, with explicit fault boundaries."""

import asyncio
import json
import os
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path

import pytest
from apps.api.settings import Settings
from scripts.d8_budget import BUDGET_ID, BUDGET_USD, ROUND_USD

from tests.d4_browser_acceptance import D4Application
from tests.d4_browser_acceptance import browser as assistant_page
from tests.test_d2_assistant_integration import BASE, ok
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import ledger, procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[1]


class D8Application(D4Application):
    def __init__(self, c, *, paid=False):
        super().__init__(c)
        self.env.update(
            CASEFLOW_D8_API_PORT=str(self.port),
            MOCKCORP_PROVIDER_GRANT_SECRET=self.env["PROVIDER_GRANT_SECRET"],
        )
        if paid:
            assert os.environ.get("CASEFLOW_D8_SMOKE_APPROVED") == "yes"
            providers = []
            for p in Settings().planning_providers:
                providers.append(
                    {**p.model_dump(mode="json"), "api_key": p.api_key.get_secret_value()}
                )
            self.env.update(
                PLANNING_PROVIDERS=json.dumps(providers),
                ASSISTANT_MODEL_ENABLED="true",
                ASSISTANT_BUDGET_ID=BUDGET_ID,
                ASSISTANT_BUDGET_USD=str(BUDGET_USD),
                ASSISTANT_ROUND_USD=str(ROUND_USD),
                CASEFLOW_D8_REAL_MODEL="yes",
            )

    def spawn(self, label, code):
        if label.startswith("api"):
            code = "import runpy; runpy.run_module('tests.d8_api_process',run_name='__main__')"
        return super().spawn(label, code)

    async def close(self):
        # Preserve durable diagnostics before verify_integration removes this owned DB.
        for process in self.processes:
            self.stop(process)
        async with self.c["service"].connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT id,status,current_gate,plan_hash FROM approval_requests "
                    "WHERE id=ANY(%s)",
                    (self.request_ids,),
                )
            ).fetchall()
            jobs = await (
                await conn.execute(
                    "SELECT request_id,status,runs,failures,last_error FROM background_jobs "
                    "WHERE request_id=ANY(%s)",
                    (self.request_ids,),
                )
            ).fetchall()
            runs = await (
                await conn.execute(
                    "SELECT request_id,journal FROM execution_runs WHERE request_id=ANY(%s)",
                    (self.request_ids,),
                )
            ).fetchall()
        (self.output / "last-state.json").write_text(
            json.dumps(
                dict(
                    requests=rows,
                    worker=jobs,
                    executions=[
                        dict(
                            request_id=r["request_id"],
                            status=r["journal"]["status"],
                            steps=[
                                {
                                    k: s.get(k)
                                    for k in (
                                        "step_id",
                                        "operation",
                                        "status",
                                        "key",
                                        "outcome_unknown",
                                    )
                                }
                                for s in r["journal"]["steps"]
                            ],
                        )
                        for r in runs
                    ],
                    supplier=self.c["store"].snapshot(self.c["tenant"]),
                ),
                default=str,
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        await super().close()


async def page(live, action, hash, **kwargs):
    output = live.output / f"d8-{live.browser_count:02}-{action}"
    live.browser_count += 1
    output.mkdir()
    runtime = live.output / "browser-runtime"
    runtime.mkdir(exist_ok=True)
    result = await asyncio.to_thread(
        subprocess.run,
        [shutil.which("node"), str(ROOT / "scripts/d8_browser_acceptance.mjs")],
        cwd=ROOT,
        env={
            **live.env,
            "CASEFLOW_D8_BROWSER": json.dumps(
                dict(baseUrl=live.url, output=str(output), action=action, hash=hash, **kwargs)
            ),
            "TMP": str(runtime),
            "TEMP": str(runtime),
        },
        capture_output=True,
        encoding="utf-8",
        timeout=180,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    (output / "stdout.log").write_text(result.stdout, encoding="utf-8")
    (output / "stderr.log").write_text(result.stderr, encoding="utf-8")
    assert result.returncode == 0, result.stderr + "\n" + str(output)
    return json.loads((output / "network-and-result.json").read_text(encoding="utf-8"))


async def create(live, *, partial=False):
    actor = "hr" if partial else "emp"
    lines = [dict(item_id="ci-seat", quantity=1, assignee_ids=["emp"])]
    if partial:
        lines.append(dict(item_id="sandbox-seat", quantity=2, assignee_ids=["emp", "peer"]))
    prepared = await assistant_page(
        live,
        "prepare",
        actor=actor,
        goal="核对研发工具使用人",
        purpose="D8办理跟进测试",
        lines=lines,
    )
    submitted = await assistant_page(live, "submit", actor=actor, hash=prepared["hash"])
    rid = submitted["submission"]["id"]
    live.request_ids.append(rid)
    return prepared["hash"], rid


async def real_receipts(c, rid):
    async with c["service"].connection() as conn:
        entries = await (
            await conn.execute("SELECT journal FROM execution_runs WHERE request_id=%s", (rid,))
        ).fetchone()
        rows = await (
            await conn.execute(
                "SELECT key,status_code,response FROM mockcorp_receipts "
                "WHERE tenant=%s AND key=ANY(%s)",
                (c["tenant"], [s["key"] for s in entries["journal"]["steps"] if s.get("key")]),
            )
        ).fetchall()
    return [
        dict(
            key=r["key"],
            status_code=r["status_code"],
            operation=r["response"].get("operation"),
            result=r["response"].get("result"),
            dry_run=r["response"].get("dry_run"),
        )
        for r in rows
    ]


async def assert_model(result, state):
    explanation = result["explanation"]
    assert explanation["mode"] == "model" and explanation["decision"]["state"] == state
    assert explanation["model_response"]["protocol"] == "validated"
    assert explanation["model_response"]["schema"] == "followup.v1"
    assert explanation["model_response"]["finish_reason"] == "stop"
    assert explanation["usage"]["input_tokens"] > 0 and explanation["usage"]["output_tokens"] > 0
    assert Decimal(explanation["usage"]["reserved_usd"]) <= Decimal(".06")
    assert result["usedOriginalEntry"]
    assert explanation["decision"]["next_action"] == (
        "reconcile" if state == "unknown" else "review_remaining"
    )


@pytest.mark.parametrize("paid", [False, True], ids=["deterministic", "real_model"])
async def test_unknown_accepted_order_original_key_recovery_pages(procurement, paid):
    c = procurement
    live = D8Application(c, paid=paid)
    try:
        await live.start()
        hash, rid = await create(live)
        live.stop(live.worker)
        marker = live.output / "supplier-accepted-response-lost.txt"
        live.env.update(
            CASEFLOW_P8_MARKER=str(marker),
            CASEFLOW_P8_BOUNDARY="order_1",
            CASEFLOW_P8_QUEUE=live.queue,
        )
        live.worker = live.spawn(
            "worker-lost-response",
            "import runpy; runpy.run_module('tests.p8_paid_worker_barrier',run_name='__main__')",
        )
        await live.browser("approve", "lead", rid, purpose="D8办理跟进测试")
        async with asyncio.timeout(100):
            while not marker.exists():
                assert live.worker.poll() is None, str(live.output)
                await asyncio.sleep(0.1)
        live.stop(live.worker)
        before = c["store"].snapshot(c["tenant"])
        assert (
            len(before["orders"]) == 1
            and len(before["seats"]) == 0
            and before["balance_cents"] == 9994500
        )
        receipts_before = await real_receipts(c, rid)
        assert (
            len(receipts_before) == 1
            and receipts_before[0]["status_code"] == 201
            and receipts_before[0]["dry_run"] is False
        )
        feed = ok(
            await live.client.get(
                BASE + "/" + hash.split("/")[-1] + "/followup/approval/" + rid, headers=auth("emp")
            )
        )
        assert feed["facts"]["progress"]["state"] == "unknown"
        old_key = next(
            e["key"] for e in feed["facts"]["effects"] if e["operation"] == "money.create_order"
        )
        assert receipts_before[0]["key"] == old_key
        old_pid = live.api.pid
        live.stop(live.api)
        await live.start_api("api-restarted")
        assert old_pid != live.api.pid
        result = await page(
            live,
            "explain" if paid else "observe",
            hash,
            expected="结果未知",
            realModel=paid,
            actionLabel="进入原键核对" if paid else None,
        )
        if paid:
            await assert_model(result, "unknown")
        assert c["store"].snapshot(c["tenant"]) == before
        live.start_worker("worker-restarted")
        final = await live.until(rid, "succeeded")
        await page(live, "observe", hash, expected="业务成功")
        state = c["store"].snapshot(c["tenant"])
        account = await ledger(c)
        assert len(state["orders"]) == len(state["seats"]) == 1
        assert (
            state["orders"] == before["orders"]
            and state["balance_cents"] == before["balance_cents"]
        )
        assert len([e for e in account["items"] if e["entry_type"] == "purchase"]) == 1
        assert account["journal_total_cents"] == state["balance_cents"]
        assert (
            next(
                s["key"]
                for s in final["execution"]["steps"]
                if s["operation"] == "money.create_order"
            )
            == old_key
        )
        protocol = [
            line
            for p in live.output.glob("worker*.log")
            for line in p.read_text(encoding="utf-8").splitlines()
            if "mcp_" in line
        ]
        assert any("mcp_initialized" in s for s in protocol) and any(
            "mcp_tools_listed" in s for s in protocol
        )
        assert any("tool=execution.receipt status=200" in s for s in protocol)
        live.report(
            dict(
                result="passed",
                scenario="unknown",
                paid=paid,
                before=before,
                final=final,
                state=state,
                ledger=account,
                receipts=await real_receipts(c, rid),
                receipt_before=receipts_before,
                page=result,
                mcp=protocol,
                fault="real MCP supplier exits after actual order commit before response",
            )
        )
    finally:
        await live.close()


@pytest.mark.parametrize("paid", [False, True], ids=["deterministic", "real_model"])
async def test_partial_delivery_remaining_correction_pages(procurement, paid):
    c = procurement
    live = D8Application(c, paid=paid)
    try:
        await live.start()
        hash, rid = await create(live, partial=True)
        await live.browser("approve", "lead", rid, purpose="D8办理跟进测试")
        await live.until(rid, "awaiting_approval", "finance", actor="hr")
        assert not c["store"].snapshot(c["tenant"])["orders"]
        live.stop(live.worker)
        marker = live.output / "first-seat-delivered.txt"
        live.env.update(
            CASEFLOW_P8_MARKER=str(marker),
            CASEFLOW_P8_BOUNDARY="bind_1_1",
            CASEFLOW_P8_QUEUE=live.queue,
        )
        live.worker = live.spawn(
            "worker-partial-delivery",
            "import runpy; runpy.run_module('tests.p8_paid_worker_barrier',run_name='__main__')",
        )
        await live.browser("approve", "finance", rid, purpose="D8办理跟进测试")
        async with asyncio.timeout(100):
            while not marker.exists():
                assert live.worker.poll() is None, str(live.output)
                await asyncio.sleep(0.1)
        live.stop(live.worker)
        original = ok(await live.client.get("/v1/approval-requests/" + rid, headers=auth("hr")))
        before = c["store"].snapshot(c["tenant"])
        assert len(before["orders"]) == 2 and len(before["seats"]) == 1
        result = await page(
            live,
            "explain" if paid else "observe",
            hash,
            actor="hr",
            expected="部分完成",
            realModel=paid,
            actionLabel="核对保留效果与原补正流程" if paid else None,
        )
        if paid:
            await assert_model(result, "partial")
            assert result["explanation"]["decision"]["delivered_seats"] == 1
            assert result["explanation"]["decision"]["remaining_seats"] == 2
        assert c["store"].snapshot(c["tenant"]) == before
        # The user stops the partially completed original before a remaining-scope successor.
        await page(live, "cancel", hash, actor="hr", requestId=rid)
        live.start_worker("worker-original-reconcile")
        await live.browser("return_correction", "finance", rid, purpose="D8办理跟进测试")
        prepared = await assistant_page(
            live,
            "prepare",
            actor="hr",
            hash=hash,
            goal="保留已付和已交付，只补剩余原许可使用人",
            purpose="D8剩余补正",
            lines=[
                dict(item_id="ci-seat", quantity=1, assignee_ids=["emp"]),
                dict(item_id="sandbox-seat", quantity=2, assignee_ids=["emp", "peer"]),
            ],
            revisionOf=rid,
        )
        successor = await assistant_page(
            live, "submit", actor="hr", hash=prepared["hash"], mobile=True
        )
        child = successor["submission"]["id"]
        live.request_ids.append(child)
        value = ok(await live.client.get("/v1/approval-requests/" + child, headers=auth("hr")))
        assert value["snapshot"]["procurement"]["total_cents"] == 0
        assert [g["gate_id"] for g in value["gates"]] == [
            "procurement",
            "finance",
        ]
        assert c["store"].snapshot(c["tenant"]) == before
        await live.browser("approve", "lead", child, purpose="D8剩余补正")
        await live.until(child, "awaiting_approval", "finance", actor="hr")
        assert c["store"].snapshot(c["tenant"]) == before
        await live.browser("approve", "finance", child, purpose="D8剩余补正")
        final = await live.until(child, "succeeded", actor="hr")
        await page(
            live,
            "observe",
            hash,
            actor="hr",
            expected="原流程已停止",
        )
        state = c["store"].snapshot(c["tenant"])
        account = await ledger(c)
        assert (
            state["orders"] == before["orders"]
            and state["balance_cents"] == before["balance_cents"]
        )
        assert len(state["seats"]) == 3 and all(
            state["seats"][k] == v for k, v in before["seats"].items()
        )
        assert len([e for e in account["items"] if e["entry_type"] == "purchase"]) == 2
        assert final["procurement_result"]["delivered_seats"] == 3
        live.report(
            dict(
                result="passed",
                scenario="partial",
                paid=paid,
                original=original,
                retained=before,
                final=final,
                state=state,
                ledger=account,
                page=result,
                original_receipts=await real_receipts(c, rid),
                successor_receipts=await real_receipts(c, child),
            )
        )
    finally:
        await live.close()


async def test_restart_closed_page_and_two_tabs_original_idempotency(procurement):
    c = procurement
    live = D8Application(c)
    try:
        await live.start()
        hash, rid = await create(live)
        sid = hash.split("/")[-1]
        original_session = ok(await live.client.get(BASE + "/" + sid, headers=auth("emp")))
        async with c["service"].connection() as conn:
            proof = await (
                await conn.execute(
                    "SELECT * FROM assistant_submissions WHERE session_id=%s", (sid,)
                )
            ).fetchone()
            confirmation = await (
                await conn.execute(
                    "SELECT * FROM assistant_confirmations WHERE id=%s", (proof["confirmation_id"],)
                )
            ).fetchone()
        await page(
            live,
            "twotabs",
            hash,
            expected="等待他人",
            sessionPath=BASE + "/" + sid,
            businessKey=str(proof["business_key"]),
            confirmationId=str(proof["confirmation_id"]),
            confirmationBody=dict(
                confirmation_key=str(confirmation["confirmation_key"]),
                expected_version=1,
                revision=confirmation["revision"],
                proposal_digest=confirmation["digest"],
            ),
        )
        assert not c["store"].snapshot(c["tenant"])["orders"]
        # Browser has exited; approval and completion happen while the page is closed.
        await live.browser("approve", "lead", rid, purpose="D8办理跟进测试")
        final = await live.until(rid, "succeeded")
        old = [live.api.pid, live.worker.pid]
        live.stop(live.worker)
        live.stop(live.api)
        await live.start_api("api-restarted")
        live.start_worker("worker-restarted")
        assert old != [live.api.pid, live.worker.pid]
        result = await page(live, "observe", hash, expected="业务成功")
        assert len(c["store"].snapshot(c["tenant"])["orders"]) == 1
        view = ok(await live.client.get(BASE + "/" + sid, headers=auth("emp")))
        assert view["version"] == original_session["version"] + 1
        assert len(view["submissions"]) == 1
        assert len([t for t in view["turns"] if t.get("content") == "继续"]) == 1
        live.report(
            dict(
                result="passed",
                scenario="restart_twotabs",
                final=final,
                session=view,
                page=result,
                old_pids=old,
                new_pids=[live.api.pid, live.worker.pid],
            )
        )
    finally:
        await live.close()


@pytest.mark.parametrize("change", ["cancel", "expire", "delete", "session_expire"])
async def test_cancel_expiry_and_private_session_separation_pages(procurement, change):
    c = procurement
    live = D8Application(c)
    try:
        await live.start()
        hash, rid = await create(live)
        sid = hash.split("/")[-1]
        endpoint = BASE + "/" + sid + "/followup/approval/" + rid
        feed = ok(await live.client.get(endpoint, headers=auth("emp")))
        if change == "cancel":
            ok(
                await live.client.post(
                    "/v1/approval-requests/" + rid + "/cancel", headers=auth("emp")
                )
            )
        elif change in {"expire", "session_expire"}:
            async with c["service"].connection() as conn:
                table = "approval_requests" if change == "expire" else "memory_sessions"
                await conn.execute(
                    f"UPDATE {table} SET expires_at=now()-interval '1 second' WHERE id=%s",
                    (rid if change == "expire" else sid,),
                )
                if change == "expire":
                    # Controlled clock equivalent: wake the original waiting gate/job too.
                    await conn.execute(
                        "UPDATE approval_gates SET expires_at=now()-interval '1 second' "
                        "WHERE request_id=%s AND status='pending'",
                        (rid,),
                    )
                    await conn.execute(
                        "UPDATE background_jobs SET due_at=now() WHERE request_id=%s",
                        (rid,),
                    )
            if change == "expire":
                await live.until(rid, "expired")
        else:
            ok(await live.client.delete(BASE + "/" + sid, headers=auth("emp")))
        old = feed["actions"][0]
        r = await live.client.post(
            endpoint + "/actions/" + old["id"], headers=auth("emp"), json={"token": old["token"]}
        )
        assert r.status_code in {403, 409, 410}
        result = await page(
            live,
            "gone" if change in {"delete", "session_expire"} else "observe",
            hash,
            expected="原流程已停止",
        )
        reviewer = await live.client.get("/v1/approval-requests/" + rid, headers=auth("lead"))
        assert reviewer.status_code == 200 and "turns" not in reviewer.json()["business"]
        assert (await live.client.get(endpoint, headers=auth("lead"))).status_code == 404
        assert not c["store"].snapshot(c["tenant"])["orders"]
        live.report(
            dict(
                result="passed",
                scenario=change,
                page=result,
                business=reviewer.json(),
                old_action_status=r.status_code,
            )
        )
    finally:
        await live.close()


async def test_natural_expiry_before_worker_scan_page(procurement):
    c = procurement
    live = D8Application(c)
    try:
        await live.start()
        hash, rid = await create(live)
        live.stop(live.worker)
        endpoint = BASE + "/" + hash.split("/")[-1] + "/followup/approval/" + rid
        async with c["service"].connection() as conn:
            await conn.execute(
                "UPDATE approval_requests SET expires_at=now()+interval '2 seconds' WHERE id=%s",
                (rid,),
            )
        feed = ok(await live.client.get(endpoint, headers=auth("emp")))
        old = feed["actions"][0]
        await asyncio.sleep(2.2)
        response = await live.client.post(
            endpoint + "/actions/" + old["id"], headers=auth("emp"), json={"token": old["token"]}
        )
        assert response.status_code == 409, response.text
        result = await page(live, "observe", hash, expected="审批期限已到")
        record = ok(await live.client.get("/v1/approval-requests/" + rid, headers=auth("emp")))
        assert record["expired"] and record["status"] == "awaiting_approval"
        assert not c["store"].snapshot(c["tenant"])["orders"]
        live.report(
            dict(
                result="passed",
                scenario="natural_expire",
                page=result,
                business=record,
                old_action_status=response.status_code,
                fault="test expiry deadline shortened; real time elapsed; original worker stopped",
            )
        )
    finally:
        await live.close()


async def test_actual_late_response_after_scope_revocation_page(procurement):
    c = procurement
    live = D8Application(c)
    task = None
    live.env["CASEFLOW_D8_DELAY_DIRECTORY"] = str(live.output)
    try:
        await live.start()
        hash, rid = await create(live)
        endpoint = BASE + "/" + hash.split("/")[-1] + "/followup/approval/" + rid
        (live.output / "target-path").write_text(endpoint, encoding="utf-8")
        task = asyncio.create_task(
            page(live, "late_scope", hash, expected="等待他人", barrier=str(live.output))
        )
        async with asyncio.timeout(80):
            while not (live.output / "browser-captured").exists():
                if task.done():
                    await task
                await asyncio.sleep(0.1)
        directory = ok(await live.client.get("/v1/memory/organization", headers=auth("admin")))
        ok(
            await live.client.put(
                "/v1/memory/organization",
                headers=auth("admin"),
                json=dict(
                    expected_version=directory["version"],
                    departments=directory["departments"],
                    members=[
                        {**m, "active": False} if m["id"] == "emp" else m
                        for m in directory["members"]
                    ],
                    systems=directory["systems"],
                ),
            )
        )
        (live.output / "scope-changed").write_text(
            "actual requester membership revoked", encoding="utf-8"
        )
        async with asyncio.timeout(45):
            while not (live.output / "cleared").exists():
                if task.done():
                    await task
                await asyncio.sleep(0.1)
        (live.output / "release").write_text("release authentic old response", encoding="utf-8")
        result = await task
        assert (await live.client.get(endpoint, headers=auth("emp"))).status_code == 403
        assert not c["store"].snapshot(c["tenant"])["orders"]
        assert json.loads((live.output / "captured.json").read_text()) == json.loads(
            (live.output / "sent.json").read_text()
        )
        live.report(
            dict(
                result="passed",
                scenario="scope_late",
                page=result,
                authentic_response_hash=json.loads((live.output / "sent.json").read_text()),
            )
        )
    finally:
        if task and not task.done():
            task.cancel()
        await live.close()
