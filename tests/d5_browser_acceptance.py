"""D5 real pages and independent API/worker/provider, original HR/OPA/PG/MCP."""

import asyncio
import json
import os
import shutil
import subprocess
from datetime import timedelta
from uuid import uuid4

import pytest

from tests.p7_browser_acceptance import ProcurementApplication
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p5_onboarding_integration import business_today, prepare_person, prepare_template
from tests.test_p7_procurement_integration import ledger, procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def page(live, action, **kwargs):
    output = live.output / f"d5-{live.browser_count:02}-{action}"
    live.browser_count += 1
    runtime = live.output / "browser-runtime"
    runtime.mkdir(exist_ok=True)
    result = await asyncio.to_thread(
        subprocess.run,
        [shutil.which("node"), "scripts/d5_browser_acceptance.mjs"],
        env={
            **live.env,
            "CASEFLOW_D5_BROWSER": json.dumps(
                {"baseUrl": live.url, "output": str(output), "action": action, **kwargs}
            ),
            "TMP": str(runtime),
            "TEMP": str(runtime),
        },
        capture_output=True,
        encoding="utf-8",
        timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    (output / "stdout.log").write_text(result.stdout, encoding="utf-8")
    (output / "stderr.log").write_text(result.stderr, encoding="utf-8")
    assert result.returncode == 0, result.stderr + str(output)
    return json.loads((output / "network-and-result.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("mode", ["normal", "high_risk", "future", "purchase"])
async def test_real_onboarding_assistant_pages(procurement, mode):
    c = procurement
    await prepare_template(c, permission="write" if mode == "high_risk" else "read")
    await prepare_person(
        c,
        "emp",
        username="d5_real_" + mode,
        employment_start=business_today() + timedelta(days=2) if mode == "future" else None,
    )
    live = ProcurementApplication(c)
    live.env["MOCKCORP_PROVIDER_GRANT_SECRET"] = c["holder"][
        0
    ].provider_grant_secret.get_secret_value()
    try:
        await live.start()
        stages = {"before_proposal": c["store"].snapshot(c["tenant"])}
        prepared = await page(
            live,
            "prepare",
            goal="为 Trusted emp 办理入职并准备岗位工具",
            items=["sandbox-seat", "ci-seat"] if mode == "purchase" else [],
            future=mode == "future",
        )
        before = c["store"].snapshot(c["tenant"])
        stages["before_confirmation"] = before
        assert before == stages["before_proposal"]
        submitted = await page(live, "submit", hash=prepared["hash"], mobile=True)
        rid = submitted["submission"]["id"]
        live.request_ids.append(rid)
        stages["after_submission"] = c["store"].snapshot(c["tenant"])
        assert stages["after_submission"] == before
        await page(live, "denied", hash=prepared["hash"], actor="peer")
        original_pids = [live.api.pid, live.worker.pid]
        live.stop(live.worker)
        live.stop(live.api)
        await live.start_api("api-restarted")
        live.start_worker("worker-restarted")
        assert original_pids != [live.api.pid, live.worker.pid]
        await page(live, "approve", actor="lead", hash="#request/" + rid)
        if mode == "future":
            final = await live.until(rid, "queued", actor="hr")
            # Force one actual original worker pass as well as the independent worker process.
            await c["jobs"].run(rid)
            stages["before_effective_date_worker_ran"] = c["store"].snapshot(c["tenant"])
            assert stages["before_effective_date_worker_ran"] == before
            async with c["service"].connection() as conn:
                waiting = await (
                    await conn.execute(
                        "SELECT status,last_error,due_at>now() AS future "
                        "FROM background_jobs WHERE request_id=%s",
                        (rid,),
                    )
                ).fetchone()
                assert waiting["status"] == "waiting" and waiting["future"]
                assert waiting["last_error"] == "onboarding_effective_at_pending"
            await page(
                live,
                "result",
                hash=prepared["hash"],
                mobile=True,
                expected="已批准，等待执行或生效",
            )
        else:
            if mode == "high_risk":
                await live.until(rid, "awaiting_approval", "access", actor="hr")
                stages["before_security_approval"] = c["store"].snapshot(c["tenant"])
                assert stages["before_security_approval"]["members"] == before["members"]
                await page(live, "approve", actor="security", hash="#request/" + rid)
            if mode == "purchase":
                await live.until(rid, "awaiting_approval", "procurement", actor="hr")
                await page(live, "approve", actor="lead", hash="#request/" + rid)
                await live.until(rid, "awaiting_approval", "finance", actor="hr")
                await c["jobs"].run(rid)
                middle = c["store"].snapshot(c["tenant"])
                stages["manager_only_worker_ran"] = middle
                for field in ["orders", "seats", "balance_cents"]:
                    assert middle[field] == before[field]
                await page(live, "approve", actor="finance", hash="#request/" + rid)
            final = await live.until(rid, "succeeded", actor="hr")
            await page(
                live,
                "result",
                hash=prepared["hash"],
                mobile=True,
                expectedRecipient="emp" if mode == "purchase" else None,
            )
            state = c["store"].snapshot(c["tenant"])
            assert len(state["users"]) == len(before["users"]) + 1
            assert len(state["mailboxes"]) == len(before["mailboxes"]) + 1
            assert len(state["members"]) == len(before["members"]) + 1
            if mode == "purchase":
                assert len(state["orders"]) == len(state["seats"]) == 2
                assert state["balance_cents"] == before["balance_cents"] - 505400
                assert {d["person_id"] for d in final["procurement_result"]["deliveries"]} == {
                    "emp"
                }
        receipts = []
        async with c["service"].connection() as conn:
            for step in (final.get("execution") or {}).get("steps", []):
                if step["status"] != "succeeded":
                    continue
                receipt = await (
                    await conn.execute(
                        "SELECT status_code,response FROM mockcorp_receipts "
                        "WHERE tenant=%s AND key=%s",
                        (c["tenant"], step["key"]),
                    )
                ).fetchone()
                assert receipt and receipt["status_code"] == 201
                assert receipt["response"]["result"]["id"] == step["result"]["id"]
                receipts.append({"step_id": step["step_id"], "receipt_key": step["key"]})
        account = await ledger(c)
        assert account["journal_total_cents"] == c["store"].snapshot(c["tenant"])["balance_cents"]
        stages["final"] = c["store"].snapshot(c["tenant"])
        if mode != "future":
            await c["jobs"].run(rid)
            assert c["store"].snapshot(c["tenant"]) == stages["final"]
        events = await live.client.get(f"/v1/approval-requests/{rid}/events", headers=auth("hr"))
        assert events.status_code == 200
        live.report(
            dict(
                result="passed",
                mode=mode,
                hash=prepared["hash"],
                final=final,
                receipts=receipts,
                ledger=account,
                stages=stages,
                approval_events=events.json(),
                process_restart={
                    "before": original_pids,
                    "after": [live.api.pid, live.worker.pid],
                },
                model="structured; zero calls",
            )
        )
    finally:
        await live.close()


async def test_real_hr_conversation_changes_and_batch_link_pages(procurement):
    c = procurement
    await prepare_template(c)
    for person in ["emp", "peer"]:
        await prepare_person(c, person, username="d5_modify_" + person)
    baseline = c["store"].snapshot(c["tenant"])
    live = ProcurementApplication(c)
    live.env["MOCKCORP_PROVIDER_GRANT_SECRET"] = c["holder"][
        0
    ].provider_grant_secret.get_secret_value()
    try:
        await live.start()
        revised = await page(
            live, "hr_change", goal="为 Trusted emp 办理入职，明天到岗，权限改为读写", future=True
        )
        batch = await page(
            live,
            "batch",
            goal="为两位同事准备入职与设计工具",
            people=["emp", "peer"],
            items=["design-seat"],
            mobile=True,
        )
        assert len(batch["batch"]["members"]) == 2 and batch["batch"]["demand"]
        assert c["store"].snapshot(c["tenant"]) == baseline
        live.report(
            dict(
                result="passed",
                mode="hr_changes_and_batch",
                revised=revised["hash"],
                batch=batch["batch"],
                stages={
                    "before_confirmation": baseline,
                    "after_hr_and_batch": c["store"].snapshot(c["tenant"]),
                },
                model="structured; zero calls",
            )
        )
    finally:
        await live.close()


async def test_real_onboarding_continuation_pages(procurement):
    c = procurement
    await prepare_template(c, permission="write")
    await prepare_person(c, "emp", username="d5_cont_emp")
    live = ProcurementApplication(c)
    live.env["MOCKCORP_PROVIDER_GRANT_SECRET"] = c["holder"][
        0
    ].provider_grant_secret.get_secret_value()
    try:
        await live.start()
        before = c["store"].snapshot(c["tenant"])
        prepared = await page(
            live,
            "prepare",
            goal="为 Trusted emp 办理高危入职",
        )
        submitted = await page(live, "submit", hash=prepared["hash"], mobile=True)
        rid = submitted["submission"]["id"]
        live.request_ids.append(rid)
        await page(live, "approve", actor="lead", hash="#request/" + rid)
        await live.until(rid, "awaiting_approval", "access", actor="hr")
        mid = c["store"].snapshot(c["tenant"])
        assert len(mid["users"]) == len(before["users"]) + 1
        assert len(mid["mailboxes"]) == len(before["mailboxes"]) + 1
        assert len(mid["tickets"]) == len(before["tickets"]) + 1
        assert mid["members"] == before["members"]

        parent_detail = (
            await live.client.get(f"/v1/approval-requests/{rid}", headers=auth("security"))
        ).json()
        ret = await live.client.post(
            f"/v1/approval-requests/{rid}/return-for-correction",
            headers=auth("security"),
            json={
                "operation_key": str(uuid4()),
                "source_version": parent_detail["plan_hash"],
                "gate_id": "access",
                "reason": "补充写入用途，保留已开通账号和邮箱",
                "fields": ["text"],
            },
        )
        assert ret.status_code == 200, ret.text
        cid = ret.json()["correction"]["id"]
        await live.until(rid, "cancelled", actor="hr")

        continued = await page(live, "continue_onboarding", correctionId=cid)
        submitted2 = await page(live, "submit", hash=continued["hash"], mobile=True)
        rid2 = submitted2["submission"]["id"]
        live.request_ids.append(rid2)
        assert rid2 != rid
        await page(live, "approve", actor="lead", hash="#request/" + rid2)
        await live.until(rid2, "awaiting_approval", "access", actor="hr")
        await page(live, "approve", actor="security", hash="#request/" + rid2)
        final = await live.until(rid2, "succeeded", actor="hr")
        await page(
            live,
            "result",
            hash=continued["hash"],
            mobile=True,
            expected="原入职申请状态：已完成",
        )
        after = c["store"].snapshot(c["tenant"])
        assert len(final["execution"]["steps"]) == 1
        assert len(after["members"]) == len(before["members"]) + 1
        for collection in ("users", "mailboxes", "tickets"):
            assert after[collection] == mid[collection]
        live.report(
            dict(
                result="passed",
                mode="onboarding_continuation",
                parent_id=rid,
                child_id=rid2,
                correction_id=cid,
                model="structured; zero calls",
            )
        )
    finally:
        await live.close()
