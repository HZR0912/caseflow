"""Actual browser/API/Postgres/OPA/worker/MCP supplier P7 acceptance."""

import asyncio
import contextlib
import json
import shutil
import socket
import subprocess

import pytest

from tests.p5_browser_acceptance import ROOT, LiveApplication
from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401
from tests.test_p7_procurement_integration import detail, ledger
from tests.test_p7_procurement_integration import procurement as procurement

pytestmark = pytest.mark.integration


class ProcurementApplication(LiveApplication):
    def __init__(self, c):
        super().__init__(c, "p7")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.supplier_port = sock.getsockname()[1]
        self.env["MOCKCORP_URL"] = f"http://127.0.0.1:{self.supplier_port}"
        self.env["MOCKCORP_CODE_SEAT_LIMIT"] = "1000"
        self.supplier_clock = self.output / "supplier-clock-offset"
        self.env["CASEFLOW_P7_SUPPLIER_CLOCK_OFFSET"] = str(self.supplier_clock)
        self.request_date_file = self.output / "request-date"
        self.commit_marker = self.output / "committed-before-response.json"

    async def start_replay_api(self, label="api-replay"):
        self.env.update(
            {
                "CASEFLOW_P7_API_PORT": str(self.port),
                "CASEFLOW_P7_REQUEST_DATE_FILE": str(self.request_date_file),
                "CASEFLOW_P7_COMMIT_MARKER": str(self.commit_marker),
            }
        )
        self.api = self.spawn(
            label,
            "import runpy; runpy.run_module('tests.p7_replay_api_process', run_name='__main__')",
        )
        deadline = asyncio.get_running_loop().time() + 30
        while asyncio.get_running_loop().time() < deadline:
            assert self.api.poll() is None, f"API exited; inspect {self.output}"
            try:
                response = await self.client.get("/healthz")
                if response.status_code == 200:
                    return
            except Exception:
                pass
            await asyncio.sleep(0.1)
        raise AssertionError(f"API startup timeout; inspect {self.output}")

    async def start_supplier(self):
        self.supplier = self.spawn(
            "supplier",
            "import os,uvicorn; from pathlib import Path; from types import SimpleNamespace; "
            "import apps.mockcorp.procurement as p; real=p.time.time; "
            "clock=Path(os.environ['CASEFLOW_P7_SUPPLIER_CLOCK_OFFSET']); "
            "p.time=SimpleNamespace(time=lambda: real() + "
            "(float(clock.read_text()) if clock.exists() else 0)); "
            "uvicorn.run('apps.mockcorp.main:app',"
            f"host='127.0.0.1',port={self.supplier_port},log_level='info')",
        )
        for _ in range(100):
            assert self.supplier.poll() is None, self.output
            try:
                response = await self.client.get(self.env["MOCKCORP_URL"] + "/healthz")
                if response.status_code == 200:
                    break
            except Exception:
                pass
            await asyncio.sleep(0.1)
        else:
            raise AssertionError("supplier did not start: " + str(self.output))

    async def start(self):
        await self.start_supplier()
        await self.start_api()
        self.start_worker()

    async def browser(self, action, actor="emp", request_id=None, **kwargs):
        output = self.output / f"{self.browser_count:02d}-p7-{action}-{actor}"
        self.browser_count += 1
        config = {
            "baseUrl": self.url,
            "output": str(output),
            "action": action,
            "actor": actor,
            "requestId": request_id,
            **kwargs,
        }
        runtime = self.output / "browser-runtime"
        runtime.mkdir(exist_ok=True)

        def invoke():
            return subprocess.run(
                [shutil.which("node"), str(ROOT / "scripts/p7_browser_acceptance.mjs")],
                env={
                    **self.env,
                    "CASEFLOW_P7_BROWSER": json.dumps(config),
                    "TMP": str(runtime),
                    "TEMP": str(runtime),
                },
                cwd=ROOT,
                capture_output=True,
                encoding="utf-8",
                timeout=100,
            )

        def record():
            try:
                result = invoke()
            except subprocess.TimeoutExpired as exc:
                if action == "revise_after_payment":
                    output.mkdir(exist_ok=True)
                    (output / "stdout.log").write_bytes(exc.stdout or b"")
                    (output / "stderr.log").write_bytes(exc.stderr or b"")
                    path = output / "network-and-result.json"
                    checkpoint = (
                        json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
                    )
                    checkpoint.update(result="timeout", action=action)
                    path.write_text(json.dumps(checkpoint), encoding="utf-8")
                raise
            if action == "revise_after_payment":
                (output / "stdout.log").write_text(result.stdout, encoding="utf-8")
                (output / "stderr.log").write_text(result.stderr, encoding="utf-8")
            return result

        result = await asyncio.to_thread(record)
        assert result.returncode == 0, result.stderr[-4000:] + "\n" + str(output)
        report = json.loads((output / "browser.json").read_text(encoding="utf-8"))
        assert report["result"] == "passed", report
        return report


async def test_real_p7_pages_low_high_and_unassigned_refund(procurement):
    c = procurement
    live = ProcurementApplication(c)
    proofs = []
    try:
        await live.start()
        for purpose, actor, item, quantity, people in [
            ("页面低额开发工具", "emp", "ci-seat", 1, None),
            ("页面高额沙箱工具", "hr", "sandbox-seat", 2, ["emp", "peer"]),
        ]:
            report = await live.browser(
                "submit",
                actor=actor,
                purpose=purpose,
                lines=[{"item_id": item, "quantity": quantity, "assignee_ids": people}],
            )
            row = report["submission"]
            live.request_ids.append(row["id"])
            before = c["store"].snapshot(c["tenant"])
            await live.browser("approve", "lead", row["id"], purpose=purpose)
            if quantity == 2:
                await live.until(row["id"], "awaiting_approval", "finance", actor=actor)
                state = c["store"].snapshot(c["tenant"])
                assert (
                    state["orders"] == before["orders"]
                    and state["balance_cents"] == before["balance_cents"]
                )
                # A real API+worker restart between the two approvals.
                old_pids = [live.api.pid, live.worker.pid]
                live.stop(live.worker)
                live.stop(live.api)
                await live.start_api("api-restarted")
                live.start_worker("worker-restarted")
                assert old_pids != [live.api.pid, live.worker.pid]
                await live.browser("approve", "finance", row["id"], purpose=purpose)
            final = await live.until(row["id"], "succeeded", actor=actor)
            await live.browser("observe", actor, row["id"], purpose=purpose, status="delivered")
            proofs.append(
                {"id": row["id"], "status": final["status"], "amount": row["total_cents"]}
            )
        # Actual page buys stock without assigned people. It must stay unassigned,
        # then an independently approved refund handles the undelivered purchase.
        purpose = "页面待交付设计工具"
        report = await live.browser(
            "submit", purpose=purpose, lines=[{"item_id": "design-seat", "quantity": 2}]
        )
        row = report["submission"]
        live.request_ids.append(row["id"])
        await live.browser("approve", "lead", row["id"], purpose=purpose)
        await live.until(row["id"], "awaiting_approval", "finance")
        await live.browser("approve", "finance", row["id"], purpose=purpose)
        stopped = await live.until(row["id"], "blocked")
        assert stopped["procurement_result"]["status"] == "purchased_unassigned"
        await live.browser(
            "observe", "finance", row["id"], purpose=purpose, status="purchased_unassigned"
        )
        state = c["store"].snapshot(c["tenant"])
        assert len(state["orders"]) == 3 and len(state["seats"]) == 3
        assert state["balance_cents"] == 10000000 - 5500 - 999800 - 519800
        refund_reason = "页面未开通退款"
        refund = (
            await live.browser(
                "refund",
                "emp",
                row["id"],
                purpose=purpose,
                amount=519800,
                refundReason=refund_reason,
            )
        )["submission"]
        live.request_ids.append(refund["id"])
        await live.browser("approve", "lead", refund["id"], purpose=refund_reason)
        await live.until(refund["id"], "awaiting_approval", "finance")
        assert not c["store"].snapshot(c["tenant"])["refunds"]
        await live.browser("approve", "finance", refund["id"], purpose=refund_reason)
        await live.until(refund["id"], "succeeded")
        await live.browser(
            "observe", "finance", refund["id"], purpose=refund_reason, status="退款收据已确认"
        )
        state = c["store"].snapshot(c["tenant"])
        assert len(state["orders"]) == 3 and len(state["refunds"]) == 1
        assert state["balance_cents"] == 8994700
        protocol_events = [
            line
            for path in sorted(live.output.glob("worker*.log"))
            for line in path.read_text(encoding="utf-8").splitlines()
            if "core.tools.mcp_gateway:mcp_" in line
        ]
        for required in (
            "mcp_initialized server=",
            "mcp_tools_listed count=",
            "mcp_tool_completed tool=money.create_order status=201",
            "mcp_tool_completed tool=money.bind_seat status=201",
            "mcp_tool_completed tool=money.refund status=201",
        ):
            assert any(required in line for line in protocol_events), required
        live.report(
            {
                "result": "passed",
                "scenarios": proofs,
                "unassigned_request": row["id"],
                "orders": 3,
                "seats": 3,
                "refunds": 1,
                "balance": state["balance_cents"],
                "mcp_protocol_events": protocol_events,
                "transport": "Edge + HTTP API/quote + real OPA/Postgres/worker "
                "+ MCP stdio money writes",
            }
        )
    finally:
        await live.close()


async def test_real_page_recovers_paid_initial_submission_after_midnight_and_restart(
    procurement,
):
    c = procurement
    live = ProcurementApplication(c)
    continue_file = live.output / "continue-replay"
    lost_response_file = live.output / "initial-response-lost"
    purpose = "页面已付款跨日恢复原采购"
    browser_task = None
    try:
        live.request_date_file.write_text("2026-12-31", encoding="utf-8")
        await live.start_supplier()
        await live.start_replay_api()
        live.start_worker()
        browser_task = asyncio.create_task(
            live.browser(
                "submit_replay",
                actor="emp",
                purpose=purpose,
                lines=[{"item_id": "ci-seat", "quantity": 1}],
                continueFile=str(continue_file),
                lostResponseFile=str(lost_response_file),
                expectInitialResponseLoss=True,
            )
        )
        deadline = asyncio.get_running_loop().time() + 90
        while not live.commit_marker.exists() and asyncio.get_running_loop().time() < deadline:
            if browser_task.done():
                await browser_task
                pytest.fail("browser exited before the API commit barrier")
            await asyncio.sleep(0.1)
        assert live.commit_marker.exists(), f"API did not commit; inspect {live.output}"
        committed = json.loads(live.commit_marker.read_text(encoding="utf-8"))
        request_id = committed["id"]
        live.request_ids.append(request_id)
        original_pids = [live.api.pid, live.worker.pid]
        live.stop(live.api)
        deadline = asyncio.get_running_loop().time() + 20
        while not lost_response_file.exists() and asyncio.get_running_loop().time() < deadline:
            if browser_task.done():
                await browser_task
                pytest.fail("browser exited instead of retaining the failed attempt")
            await asyncio.sleep(0.1)
        assert lost_response_file.exists(), "the committed HTTP response was not lost"
        live.stop(live.worker)
        live.request_date_file.write_text("2027-01-01", encoding="utf-8")
        await live.start_replay_api("api-after-midnight")
        live.start_worker("worker-after-midnight")
        assert original_pids != [live.api.pid, live.worker.pid]

        details = await live.client.get(f"/v1/approval-requests/{request_id}", headers=auth("emp"))
        assert details.status_code == 200, details.text
        assert details.json()["status"] == "awaiting_approval"
        assert details.json()["plan_hash"] == committed["plan_hash"]
        assert (await live.browser("approve", "lead", request_id, purpose=purpose))[
            "result"
        ] == "passed"
        paid = await live.until(request_id, "succeeded")
        before_supplier = c["store"].snapshot(c["tenant"])
        before_ledger = await ledger(c)
        async with c["service"].connection() as conn:
            before_journal = await (
                await conn.execute(
                    "SELECT journal FROM execution_runs WHERE request_id=%s", (request_id,)
                )
            ).fetchone()
            before_receipts = await (
                await conn.execute(
                    "SELECT key,fingerprint,status_code,response FROM mockcorp_receipts "
                    "WHERE tenant=%s ORDER BY key",
                    (c["tenant"],),
                )
            ).fetchall()

        continue_file.write_text(
            json.dumps({"request_id": request_id, "plan_hash": paid["plan_hash"]}),
            encoding="utf-8",
        )
        browser_report = await browser_task
        assert browser_report["recovered"] == {"id": request_id, "status": "succeeded"}
        after_supplier = c["store"].snapshot(c["tenant"])
        after_ledger = await ledger(c)
        async with c["service"].connection() as conn:
            after_journal = await (
                await conn.execute(
                    "SELECT journal FROM execution_runs WHERE request_id=%s", (request_id,)
                )
            ).fetchone()
            after_receipts = await (
                await conn.execute(
                    "SELECT key,fingerprint,status_code,response FROM mockcorp_receipts "
                    "WHERE tenant=%s ORDER BY key",
                    (c["tenant"],),
                )
            ).fetchall()
            rows = await (
                await conn.execute(
                    "SELECT count(*) AS n FROM approval_requests WHERE tenant=%s", (c["tenant"],)
                )
            ).fetchone()
        assert paid["plan_hash"] == details.json()["plan_hash"]
        assert rows["n"] == 1
        assert after_supplier == before_supplier
        assert after_journal == before_journal
        assert after_receipts == before_receipts
        assert after_ledger["journal_total_cents"] == before_ledger["journal_total_cents"]
        assert len(after_supplier["orders"]) == len(after_supplier["seats"]) == 1
        assert after_supplier["balance_cents"] == after_ledger["journal_total_cents"] == 9_994_500
        live.report(
            {
                "result": "passed",
                "request_id": request_id,
                "status": browser_report["recovered"]["status"],
                "plan_hash": paid["plan_hash"],
                "first_default_date": "2026-12-31",
                "replay_default_date": "2027-01-01",
                "first_response_lost_after_commit": browser_report["submission_response_lost"],
                "api_worker_restarted": True,
                "process_ids_changed": original_pids != [live.api.pid, live.worker.pid],
                "original_key_read_only_recovery": browser_report["recovery_method"] == "GET",
                "no_second_submission": len(browser_report["sent_submissions"]) == 1,
                "orders": 1,
                "seats": 1,
                "balance_cents": after_supplier["balance_cents"],
                "transport": "Edge + real HTTP API + PostgreSQL + OPA + restarted worker "
                "+ MockCorp MCP stdio supplier writes",
                "browser": browser_report,
            }
        )
    finally:
        if browser_task and not browser_task.done():
            continue_file.write_text("cleanup", encoding="utf-8")
            with contextlib.suppress(Exception):
                await browser_task
        await live.close()


async def test_real_page_expired_revision_keeps_original_approval_live(procurement, tmp_path):
    c = procurement
    live = ProcurementApplication(c)
    ready = tmp_path / "quote-ready"
    release = tmp_path / "expire-quote"
    purpose = "页面过期修订保留流程"
    try:
        await live.start()
        account_before = await c["client"].get("/v1/procurement/account", headers=auth("finance"))
        assert account_before.status_code == 200, account_before.text
        submitted = await live.browser(
            "submit",
            purpose=purpose,
            lines=[{"item_id": "sandbox-seat", "quantity": 2}],
        )
        parent = submitted["submission"]
        live.request_ids.append(parent["id"])
        await live.browser("approve", "lead", parent["id"], purpose=purpose)
        original = await live.until(parent["id"], "awaiting_approval", "finance")
        gates_before = original["gates"]
        supplier_before = c["store"].snapshot(c["tenant"])

        operation = asyncio.create_task(
            live.browser(
                "revise_expired",
                purpose=purpose,
                request_id=parent["id"],
                listStatus="awaiting_approval",
                expectedParentStatus="awaiting_approval",
                expectedParentGate="独立财务付款批准",
                quoteReady=str(ready),
                expireQuote=str(release),
            )
        )
        for _ in range(600):
            if ready.exists():
                break
            assert live.worker.poll() is None, f"worker exited; inspect {live.output}"
            await asyncio.sleep(0.1)
        else:
            pytest.fail(f"browser did not obtain the real supplier quote: {live.output}")
        live.supplier_clock.write_text("1000", encoding="ascii")
        release.write_text("expire", encoding="ascii")
        proof = await operation
        live.supplier_clock.write_text("0", encoding="ascii")

        current = await detail(c, parent["id"])
        assert proof["parentAfterRejectedRevision"]
        assert current["status"] == "awaiting_approval" and current["current_gate"] == "finance"
        assert current["plan_hash"] == parent["plan_hash"]
        assert current["gates"] == gates_before
        assert c["store"].snapshot(c["tenant"]) == supplier_before
        assert current.get("procurement_relations", []) == []
        assert (
            await live.browser(
                "approve",
                "finance",
                parent["id"],
                purpose=purpose,
                listStatus="awaiting_approval",
            )
        )["result"] == "passed"
        final = await live.until(parent["id"], "blocked")
        after = c["store"].snapshot(c["tenant"])
        assert final["plan_hash"] == parent["plan_hash"]
        assert final["waiting_reason"] == (
            "procurement_purchased_unassigned_requester_finance_followup"
        )
        assert final["procurement_result"]["status"] == "purchased_unassigned"
        assert [gate["status"] for gate in final["gates"]] == ["completed", "completed"]
        assert len(after["orders"]) == 1
        assert after["balance_cents"] == supplier_before["balance_cents"] - 999800
        assert not after["seats"]
        live.report(
            {
                "result": "passed",
                "request_id": parent["id"],
                "failed_revision": proof["requests"],
                "original_status_after_failure": current["status"],
                "original_gate_after_failure": current["current_gate"],
                "original_plan_preserved": current["plan_hash"] == parent["plan_hash"],
                "original_finance_decision_recorded": (
                    final["gates"][-1]["decision"]["actor"] == "finance"
                ),
                "post_payment_delivery_state": final["procurement_result"]["status"],
                "orders": len(after["orders"]),
                "seats": len(after["seats"]),
                "transport": "real Edge + API + supplier HTTP + PostgreSQL + OPA + worker",
            }
        )
    finally:
        live.supplier_clock.write_text("0", encoding="ascii")
        await live.close()


async def test_real_page_revision_creates_fresh_approval_and_executes_once(procurement):
    c = procurement
    live = ProcurementApplication(c)
    purpose = "页面成功修订重新审批"
    try:
        await live.start()
        parent = (
            await live.browser(
                "submit",
                purpose=purpose,
                lines=[{"item_id": "sandbox-seat", "quantity": 2}],
            )
        )["submission"]
        live.request_ids.append(parent["id"])
        await live.browser("approve", "lead", parent["id"], purpose=purpose)
        await live.until(parent["id"], "awaiting_approval", "finance")

        revised = await live.browser(
            "revise",
            purpose=purpose,
            request_id=parent["id"],
            listStatus="awaiting_approval",
        )
        child = revised["submission"]
        live.request_ids.append(child["id"])
        assert child["id"] != parent["id"]
        assert child["status"] == "awaiting_approval"
        assert child["gates"] == [{"gate_id": "procurement", "status": "pending", "decision": None}]
        await live.until(parent["id"], "cancelled")
        child_detail = await detail(c, child["id"])
        assert any(
            relation["id"] == parent["id"] and relation["direction"] == "parent"
            for relation in child_detail["procurement_relations"]
        )
        assert not c["store"].snapshot(c["tenant"])["orders"]

        await live.browser(
            "approve",
            "lead",
            child["id"],
            purpose=purpose,
            listStatus="awaiting_approval",
        )
        completed = await live.until(child["id"], "succeeded")
        state = c["store"].snapshot(c["tenant"])
        assert len(state["orders"]) == 1
        assert len(state["seats"]) == 1
        assert state["orders"][next(iter(state["orders"]))]["item"] == "ci-seat"
        assert state["balance_cents"] == 9994500
        assert not any(order["item"] == "sandbox-seat" for order in state["orders"].values())
        assert completed["status"] == "succeeded"
        live.report(
            {
                "result": "passed",
                "parent_id": parent["id"],
                "successor_id": child["id"],
                "parent_status": "cancelled",
                "successor_status": completed["status"],
                "successor_gate_decision": child["gates"],
                "orders": len(state["orders"]),
                "balance_cents": state["balance_cents"],
                "transport": "real Edge + API + supplier HTTP + PostgreSQL + OPA + worker",
            }
        )
    finally:
        await live.close()


async def test_real_page_full_refund_recovery_reuses_same_business_key(procurement):
    c = procurement
    live = ProcurementApplication(c)
    purpose = "页面全额退款同键恢复采购"
    refund_reason = "页面全额未开通退款"
    try:
        await live.start()
        parent = (
            await live.browser(
                "submit",
                purpose=purpose,
                lines=[{"item_id": "ci-seat", "quantity": 2}],
            )
        )["submission"]
        live.request_ids.append(parent["id"])
        await live.browser("approve", "lead", parent["id"], purpose=purpose)
        parent_state = await live.until(parent["id"], "blocked")
        assert parent_state["waiting_reason"] == (
            "procurement_purchased_unassigned_requester_finance_followup"
        )
        assert parent_state["procurement_result"]["status"] == "purchased_unassigned"
        before = c["store"].snapshot(c["tenant"])
        assert len(before["orders"]) == 1 and not before["seats"]

        recovery = await live.browser(
            "refund_recovery",
            actor="emp",
            purpose=purpose,
            parentStatus="blocked",
            request_id=parent["id"],
            amount=11000,
            refundReason=refund_reason,
        )
        refund_id = recovery["submission"]["id"]
        live.request_ids.append(refund_id)
        assert recovery["recovered"]["id"] == refund_id
        assert recovery["recovered"]["status"] == "succeeded"
        refund_result = await detail(c, refund_id)
        assert refund_result["status"] == "succeeded"
        assert refund_result["business"]["financials"]["original_paid_cents"] == 11000
        assert refund_result["business"]["financials"]["version_payable_cents"] == 0
        assert [gate["decision"]["actor"] for gate in refund_result["gates"]] == [
            "lead",
            "finance",
        ]
        calls = [
            request for request in recovery["requests"] if request["path"].endswith("/refunds")
        ]
        assert len(calls) == 1
        assert recovery["recovery_key"] == calls[0]["idempotency_key"]
        assert recovery["recovery_method"] == "GET"
        assert calls[0]["amount_cents"] == 11000
        assert calls[0]["status"] == 200

        state = c["store"].snapshot(c["tenant"])
        assert len(state["orders"]) == len(state["refunds"]) == 1
        assert not state["seats"]
        assert state["orders"][next(iter(state["orders"]))]["refunded_cents"] == 11000
        assert state["balance_cents"] == 10000000
        page = await ledger(c)
        assert len([entry for entry in page["items"] if entry["entry_type"] == "refund"]) == 1
        assert page["journal_total_cents"] == 10000000
        async with c["service"].connection() as conn:
            related = await (
                await conn.execute(
                    "SELECT parent_request_id,request_id,reason FROM procurement_revisions "
                    "WHERE tenant=%s AND parent_request_id=%s ORDER BY request_id",
                    (c["tenant"], parent["id"]),
                )
            ).fetchall()
            operation_rows = await (
                await conn.execute(
                    "SELECT kind,parent_request_id,result_request_id FROM procurement_operations "
                    "WHERE tenant=%s AND business_key=%s",
                    (c["tenant"], calls[0]["idempotency_key"]),
                )
            ).fetchall()
        assert len(related) == 1 and related[0]["request_id"] == refund_id
        assert len(operation_rows) == 1 and operation_rows[0]["kind"] == "refund"
        assert operation_rows[0]["parent_request_id"] == parent["id"]
        live.report(
            {
                "result": "passed",
                "parent_id": parent["id"],
                "refund_id": refund_id,
                "refund_business_key": calls[0]["idempotency_key"],
                "same_key_replay": True,
                "orders": len(state["orders"]),
                "refunds": len(state["refunds"]),
                "refund_ledger_rows": 1,
                "balance_cents": state["balance_cents"],
                "transport": "real Edge + API + supplier HTTP + PostgreSQL + OPA + worker",
            }
        )
    finally:
        await live.close()
