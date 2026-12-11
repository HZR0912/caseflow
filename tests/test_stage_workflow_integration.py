"""P2: real API, PostgreSQL, OPA and durable MockCorp supplier."""

import asyncio
import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from apps.api.settings import Settings
from arq import Worker
from arq.connections import RedisSettings, create_pool
from core.errors import ApprovalError
from core.graph.approval import build_stage_graph
from core.graph.approval_service import digest
from core.jobs.worker import close_worker, dispatch_due, resume_execution, serialize
from core.tools.grant import CallAuthorizer

from tests.test_p0_p1_http_closure import auth, closed, freeze_legacy_request, opa_server

pytestmark = pytest.mark.integration
__all__ = ["closed", "opa_server"]


async def auto_body(c, extra_facts=None):
    body = {
        "text": "为张三(zhangsan)办理入职账号邮箱和代码权限",
        "today": "2026-10-28",
        "facts": {
            "department_id": "front",
            "permission": "read",
            "role": "employee",
            "employees": [{"name": "Stage Employee", "username": "stage_employee"}],
            "quantity": 1,
            "repo_id": c["refs"]["front", "repo_id"],
            "project_id": c["refs"]["front", "project_id"],
            "email_domain": "example.com",
            "start_date": "2026-10-28",
            "end_date": "2026-12-31",
        },
    }
    body["facts"].update(extra_facts or {})
    preview = await c["client"].post("/v1/plans/preview", headers=auth("emp"), json=body)
    assert preview.status_code == 200, preview.text
    assert preview.json()["status"] == "awaiting_approval", preview.text
    body.update(
        auto_execute=True,
        confirmed_plan_digest=digest(preview.json()["plan"]),
        auto_confirmation=preview.json()["auto_confirmation"],
    )
    return body


async def submit_auto(c):
    body = await auto_body(c)
    row = await submit_legacy_v2(c, body)
    assert row["workflow_version"] == 2, row
    return row


async def submit_legacy_v2(c, body, *, actor="emp", key=None):
    """Freeze a historical v2 fixture through the unchanged business service.

    P5 forbids new automatic HTTP submissions based on arbitrary name/account strings.
    These P2 tests retain their original foundation/access split to prove historical
    snapshots, checkpoints, grants and worker recovery keep working after that boundary.
    The fixture uses the production planner and service transaction, not database writes
    or a production route bypass. P5 tests cover the new actual submission API.
    """
    return await freeze_legacy_request(c, body, actor=actor, key=key)


async def choose(c, row, who, gate, decision="approve", operation_id=None):
    return await c["client"].post(
        f"/v1/approval-requests/{row['id']}/decision",
        headers=auth(who),
        json={
            "decision": decision,
            "reason": "checked",
            "plan_hash": row["plan_hash"],
            "operation_id": operation_id or str(uuid4()),
            "gate_id": gate,
        },
    )


async def detail(c, row):
    response = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("emp"))
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.private_job_queue
async def test_two_gates_automatically_run_only_approved_steps(closed):
    c = closed
    row = await submit_auto(c)
    assert row["current_gate"] == "foundation" and row["candidate_ids"] == ["lead"]
    assert not c["store"].snapshot(c["tenant"])["users"]
    assert (await choose(c, row, "emp", "foundation")).status_code == 403
    assert (await choose(c, row, "security", "access")).status_code == 409
    operation_id = str(uuid4())
    first = await choose(c, row, "lead", "foundation", operation_id=operation_id)
    assert first.status_code == 200, first.text
    retry = await choose(c, row, "lead", "foundation", operation_id=operation_id)
    assert retry.status_code == 200, retry.text
    assert row["id"] in await c["jobs"].due()
    await c["jobs"].run(row["id"])
    middle = await detail(c, row)
    assert middle["status"] == "awaiting_approval", middle
    assert middle["current_gate"] == "access", middle
    async with c["service"].session() as (_conn, graph):
        checkpoint = await build_stage_graph(graph.checkpointer).aget_state(
            c["service"].config(row["id"])
        )
        assert checkpoint.next == ("gate_access",)
        assert any(task.interrupts for task in checkpoint.tasks)
    state = c["store"].snapshot(c["tenant"])
    assert len(state["users"]) == 1 and len(state["mailboxes"]) == 1
    assert not state["members"] and not state["tickets"]
    assert (await choose(c, row, "lead", "access")).status_code == 403
    second = await choose(c, row, "security", "access")
    assert second.status_code == 200, second.text
    await asyncio.gather(c["jobs"].run(row["id"]), c["jobs"].run(row["id"]))
    final = await detail(c, row)
    assert final["status"] == "succeeded", final
    assert all(s["status"] == "succeeded" for s in final["execution"]["steps"])
    async with c["service"].session() as (_conn, graph):
        checkpoint = await build_stage_graph(graph.checkpointer).aget_state(
            c["service"].config(row["id"])
        )
        assert checkpoint.next == () and checkpoint.values["status"] == "succeeded"
    state = c["store"].snapshot(c["tenant"])
    assert (
        len(state["users"])
        == len(state["mailboxes"])
        == len(state["members"])
        == len(state["tickets"])
        == 1
    )
    async with c["service"].connection() as conn:
        receipts = await (
            await conn.execute(
                "SELECT key FROM mockcorp_receipts WHERE tenant=%s AND key LIKE 'cf7:%%'",
                (c["tenant"],),
            )
        ).fetchall()
        assert len(receipts) == 4
        signs = await (
            await conn.execute(
                "SELECT * FROM audit_events WHERE request_id=%s AND action='approval.decide'",
                (row["id"],),
            )
        ).fetchall()
        assert len(signs) == 2
    events = await c["client"].get(f"/v1/approval-requests/{row['id']}/events", headers=auth("emp"))
    assert events.status_code == 200
    assert events.json()["items"][-1]["status"] == "succeeded"
    ids = [e["id"] for e in events.json()["items"]]
    assert ids == sorted(set(ids))
    print(
        "P2: foundation -> 2 committed resources -> access -> 4 resources / 4 receipts; "
        "no execute call"
    )


@pytest.mark.private_job_queue
async def test_real_arq_rebuilds_lost_wakeup_and_advances_both_stages(closed, monkeypatch):
    from tests.test_p6_personnel_integration import confirm, intake

    c = closed
    row = await submit_auto(c)
    assert (await choose(c, row, "lead", "foundation")).status_code == 200
    future = datetime.now(UTC) + timedelta(days=1)
    personnel = await confirm(c, await intake(c, effective=future), future)
    queue = "caseflow:test-stage:" + uuid4().hex
    monkeypatch.setattr("core.jobs.worker.QUEUE", queue)
    redis = await create_pool(
        RedisSettings.from_dsn(Settings().redis_url),
        job_serializer=serialize,
        job_deserializer=json.loads,
    )
    workers = []

    async def consume():
        worker = Worker(
            [resume_execution],
            redis_pool=redis,
            queue_name=queue,
            ctx={"jobs": c["jobs"]},
            handle_signals=False,
            burst=True,
            job_serializer=serialize,
            job_deserializer=json.loads,
            keep_result=0,
            max_tries=1,
            retry_jobs=False,
            poll_delay=0.01,
        )
        workers.append(worker)
        await worker.async_run()

    try:
        # The isolated verification database is shared by the full suite. Other
        # tenants can have durable recovery work, so the global scanner must
        # enqueue all due IDs rather than assume this is its only request.
        due = set(await c["jobs"].due())
        assert row["id"] in due
        assert "personnel:" + personnel["id"] in due
        assert await dispatch_due(c["jobs"], redis) == len(due)
        queued = await redis.zrange(queue, 0, -1)
        assert {
            item.decode().removeprefix("background:").rsplit(":", 1)[0] for item in queued
        } == due
        own = [
            item
            for item in queued
            if item.decode().removeprefix("background:").rsplit(":", 1)[0] == row["id"]
        ]
        assert len(own) == 1
        for item in queued:
            message = await redis.get(b"arq:job:" + item)
            assert b"credential" not in message and b"Bearer" not in message
        # Lose only this test's disposable wake-up, then rebuild it from PostgreSQL.
        await redis.zrem(queue, own[0])
        await redis.delete(b"arq:job:" + own[0])
        assert await dispatch_due(c["jobs"], redis) == len(due)
        await consume()
        middle = await detail(c, row)
        assert middle["current_gate"] == "access" and middle["status"] == "awaiting_approval"
        state = c["store"].snapshot(c["tenant"])
        assert len(state["users"]) == len(state["mailboxes"]) == 1
        assert not state["members"] and not state["tickets"]
        assert (await choose(c, row, "security", "access")).status_code == 200
        due = set(await c["jobs"].due())
        assert row["id"] in due
        assert await dispatch_due(c["jobs"], redis) == len(due)
        await consume()
        assert (await detail(c, row))["status"] == "succeeded"
        state = c["store"].snapshot(c["tenant"])
        assert all(len(state[kind]) == 1 for kind in ("users", "mailboxes", "members", "tickets"))
        async with c["service"].connection() as conn:
            receipts = await (
                await conn.execute(
                    "SELECT key FROM mockcorp_receipts WHERE tenant=%s AND key LIKE 'cf7:%%'",
                    (c["tenant"],),
                )
            ).fetchall()
            assert len(receipts) == 4
    finally:
        await redis.delete(queue, queue + ":health-check")
        async for key in redis.scan_iter(match=f"*{row['id']}*"):
            await redis.delete(key)
        for worker in workers:
            await close_worker(worker)
        if not workers:
            await redis.aclose(close_connection_pool=True)


@pytest.mark.parametrize("point", ["initial", "between_stages"])
async def test_cancel_while_waiting_for_candidates_cannot_reopen_request(
    closed, monkeypatch, point
):
    from core.graph import stages

    c = closed
    row = await submit_auto(c)
    if point == "between_stages":
        assert (await choose(c, row, "lead", "foundation")).status_code == 200
    reached = asyncio.Event()
    release = asyncio.Event()
    original = stages.candidates

    async def pause(*args):
        result = await original(*args)
        reached.set()
        await release.wait()
        return result

    monkeypatch.setattr(stages, "candidates", pause)
    running = asyncio.create_task(c["jobs"].run(row["id"]))
    try:
        await asyncio.wait_for(reached.wait(), timeout=15)
        cancelled = await c["client"].post(
            f"/v1/approval-requests/{row['id']}/cancel", headers=auth("emp")
        )
        assert cancelled.status_code == 200, cancelled.text
        release.set()
        await asyncio.wait_for(running, timeout=15)
    finally:
        release.set()
        if not running.done():
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
    final = await detail(c, row)
    assert final["status"] == "cancelled", final
    await c["jobs"].run(row["id"])
    state = c["store"].snapshot(c["tenant"])
    assert len(state["users"]) == (1 if point == "between_stages" else 0)
    assert not state["members"] and not state["tickets"]
    async with c["service"].connection() as conn:
        job = await (
            await conn.execute(
                "SELECT status FROM background_jobs WHERE request_id=%s", (row["id"],)
            )
        ).fetchone()
        assert job["status"] == "completed"


async def test_exhausted_receipt_checks_persist_blocked_business_state(closed):
    c = closed
    row = await submit_auto(c)
    assert (await choose(c, row, "lead", "foundation")).status_code == 200

    async def lose_response(response):
        if response.request.url.path in {"/v1/identity/users", "/v1/execution-receipts"}:
            raise httpx.ReadTimeout("isolated response loss", request=response.request)

    c["provider"].event_hooks["response"].append(lose_response)
    for _ in range(c["holder"][0].background_max_failures):
        async with c["service"].connection() as conn:
            await conn.execute(
                "UPDATE background_jobs SET due_at=now() WHERE request_id=%s", (row["id"],)
            )
        await c["jobs"].run(row["id"])
    final = await detail(c, row)
    assert final["status"] == "blocked", final
    assert final["execution"]["status"] == "blocked"
    assert final["execution"]["steps"][0]["outcome_unknown"]
    assert final["waiting_reason"] == "stage_receipt_unconfirmed"
    state = c["store"].snapshot(c["tenant"])
    assert len(state["users"]) == 1
    assert not state["mailboxes"] and not state["members"] and not state["tickets"]
    writes = [
        item
        for item in c["store"].oplog(c["tenant"])["items"]
        if item["operation"] == "identity.create_user" and not item["dry_run"]
    ]
    assert len(writes) == 1
    events = await c["client"].get(f"/v1/approval-requests/{row['id']}/events", headers=auth("emp"))
    assert events.json()["items"][-1]["status"] == "blocked"


@pytest.mark.parametrize("change", ["input", "subject", "expired", "missing"])
async def test_automation_confirmation_binds_raw_plan_input_and_identity(closed, change):
    c = closed
    body = await auto_body(c)
    actor = "emp"
    if change == "input":
        body["facts"]["employees"][0]["username"] = "replaced_employee"
    elif change == "subject":
        actor = "peer"
    elif change == "missing":
        body.pop("auto_confirmation")
    else:
        token = json.loads(c["service"].cipher.fernet.decrypt(body["auto_confirmation"].encode()))
        token["expires_at"] = "2000-01-01T00:00:00+00:00"
        body["auto_confirmation"] = (
            c["service"].cipher.fernet.encrypt(json.dumps(token).encode()).decode()
        )
    with pytest.raises(ApprovalError) as rejected:
        await submit_legacy_v2(c, body, actor=actor)
    assert rejected.value.status == 409
    assert rejected.value.detail in {"confirmed_plan_changed", "confirmed_plan_changed_or_expired"}
    assert not c["store"].snapshot(c["tenant"])["users"]


async def test_paid_plan_cannot_enter_minimal_automatic_mode(closed):
    c = closed
    body = await auto_body(c, {"paid_item": "seat", "unit_price_cents": 100})
    with pytest.raises(ApprovalError) as rejected:
        await submit_legacy_v2(c, body)
    assert rejected.value.status == 409
    assert rejected.value.detail == "auto_mode_requires_unpaid_onboarding"
    assert not c["store"].snapshot(c["tenant"])["orders"]


@pytest.mark.private_job_queue
@pytest.mark.parametrize(
    "point", ["suspended", "after_decision", "after_tool_commit", "after_stage_commit"]
)
async def test_real_process_kill_and_scan_recovery(closed, tmp_path, point):
    c = closed
    row = await submit_auto(c)
    if point in {"after_tool_commit", "after_stage_commit"}:
        assert (await choose(c, row, "lead", "foundation")).status_code == 200
    settings = c["holder"][0]
    config = {
        "opa_url": settings.opa_url,
        "env": "test",
        "auth_credentials": [item.model_dump(mode="json") for item in settings.auth_credentials],
        "execution_encryption_key": settings.execution_encryption_key.get_secret_value(),
        "provider_grant_secret": settings.provider_grant_secret.get_secret_value(),
        "provider_service_identity": "service",
        "mockcorp_url": "http://provider",
    }
    env = {
        **os.environ,
        "CASEFLOW_STAGE_SETTINGS": json.dumps(config),
        "CASEFLOW_STAGE_ROW": json.dumps({"id": row["id"], "plan_hash": row["plan_hash"]}),
    }
    marker = tmp_path / "crash-point.txt"
    process = await asyncio.to_thread(
        subprocess.Popen,
        [sys.executable, "-m", "tests.stage_process", point, str(marker)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        for _ in range(600):
            if marker.is_file():
                break
            if process.poll() is not None:
                _stdout, stderr = await asyncio.to_thread(process.communicate, timeout=5)
                pytest.fail("probe exited before fault: " + stderr.decode(errors="replace")[-3000:])
            await asyncio.sleep(0.05)
        else:
            pytest.fail("probe did not reach crash window")
        process.kill()
        await asyncio.to_thread(process.communicate, timeout=10)
        assert process.returncode != 0
    finally:
        if process.poll() is None:
            process.kill()
            await asyncio.to_thread(process.communicate, timeout=10)
    if point == "suspended":
        assert not c["store"].snapshot(c["tenant"])["users"]
        assert (await choose(c, row, "lead", "foundation")).status_code == 200
    elif point == "after_decision":
        assert not c["store"].snapshot(c["tenant"])["users"]
    else:
        assert len(c["store"].snapshot(c["tenant"])["users"]) == 1
    async with c["service"].connection() as conn:
        authorization_before = await (
            await conn.execute(
                "SELECT credential,issued_at,expires_at FROM approval_gates "
                "WHERE request_id=%s AND gate_id='foundation'",
                (row["id"],),
            )
        ).fetchone()
    # Restart a real worker process. PostgreSQL scanning alone repairs checkpoint/wakeup loss.
    restarted = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "tests.stage_process", "drain", str(marker)],
        env=env,
        capture_output=True,
        timeout=60,
    )
    assert restarted.returncode == 0, restarted.stderr.decode(errors="replace")[-3000:]
    middle = await detail(c, row)
    assert middle["status"] == "awaiting_approval" and middle["current_gate"] == "access", middle
    assert len(c["store"].snapshot(c["tenant"])["users"]) == 1
    assert not c["store"].snapshot(c["tenant"])["members"]
    async with c["service"].connection() as conn:
        authorization_after = await (
            await conn.execute(
                "SELECT credential,issued_at,expires_at FROM approval_gates "
                "WHERE request_id=%s AND gate_id='foundation'",
                (row["id"],),
            )
        ).fetchone()
        assert authorization_after == authorization_before
    assert (await choose(c, row, "security", "access")).status_code == 200
    await c["jobs"].run(row["id"])
    assert (await detail(c, row))["status"] == "succeeded"
    print(f"P2 process recovery: {point} -> killed PID {process.pid} -> restarted -> succeeded")


async def test_rejection_and_early_gate_never_invoke_unapproved_tools(closed):
    c = closed
    row = await submit_auto(c)
    assert (await choose(c, row, "security", "access")).status_code == 409
    assert (await choose(c, row, "lead", "foundation")).status_code == 200
    await c["jobs"].run(row["id"])
    assert (await choose(c, row, "security", "access", "reject")).status_code == 200
    await c["jobs"].run(row["id"])
    final = await detail(c, row)
    assert final["status"] == "rejected"
    assert len(c["store"].snapshot(c["tenant"])["users"]) == 1
    assert all(
        not item["operation"].startswith(("code.invite", "ticket.create_ticket"))
        for item in c["store"].oplog(c["tenant"])["items"]
        if not item["dry_run"]
    )


@pytest.mark.parametrize("mutation", ["revoked", "expired", "plan", "parameters"])
async def test_revocation_expiry_or_tampering_blocks_automatic_writes(closed, mutation):
    c = closed
    row = await submit_auto(c)
    operation_id = str(uuid4())
    assert (
        await choose(c, row, "lead", "foundation", operation_id=operation_id)
    ).status_code == 200
    async with c["service"].connection() as conn:
        if mutation == "revoked":
            await conn.execute(
                "UPDATE org_members SET active=false WHERE tenant=%s AND id='lead'", (c["tenant"],)
            )
        elif mutation == "expired":
            await conn.execute(
                "UPDATE approval_gates SET expires_at=now()-interval '1 second' WHERE "
                "request_id=%s AND gate_id='foundation'",
                (row["id"],),
            )
        elif mutation == "plan":
            await conn.execute(
                "UPDATE approval_requests SET "
                "snapshot=jsonb_set(snapshot,'{facts,permission}','\"write\"') WHERE id=%s",
                (row["id"],),
            )
        else:
            stored = await (
                await conn.execute(
                    "SELECT execution_payload FROM approval_requests WHERE id=%s", (row["id"],)
                )
            ).fetchone()
            plan = c["service"].cipher.open(stored["execution_payload"], c["tenant"], row["id"])
            plan.steps[0].arguments["username"] = "tampered"
            await conn.execute(
                "UPDATE approval_requests SET execution_payload=%s WHERE id=%s",
                (c["service"].cipher.seal(plan, c["tenant"], row["id"]), row["id"]),
            )
    if mutation == "revoked":
        assert (
            await choose(c, row, "lead", "foundation", operation_id=operation_id)
        ).status_code == 403
    await c["jobs"].run(row["id"])
    final = await detail(c, row)
    assert final["status"] in {"blocked", "expired"}, final
    assert not c["store"].snapshot(c["tenant"])["users"]


async def test_missing_candidate_does_not_fall_back_to_admin(closed):
    c = closed
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE org_members SET active=false WHERE tenant=%s AND id='security'", (c["tenant"],)
        )
    row = await submit_auto(c)
    assert (await choose(c, row, "lead", "foundation")).status_code == 200
    await c["jobs"].run(row["id"])
    middle = await detail(c, row)
    assert middle["status"] == "pending_assignment" and middle["candidate_ids"] == []
    assert (await choose(c, row, "admin", "access")).status_code == 403
    assert not c["store"].snapshot(c["tenant"])["members"]


async def test_opposite_decisions_replays_and_separation_of_duties(closed):
    c = closed
    # A genuine multi-role actor still cannot sign both gates or approve their own request.
    identities = [
        item.model_copy(update={"roles": ["security_admin"]}) if item.user_id == "lead" else item
        for item in c["holder"][0].auth_credentials
    ]
    c["holder"][0] = c["holder"][0].model_copy(update={"auth_credentials": identities})
    row = await submit_auto(c)
    results = await asyncio.gather(
        choose(c, row, "lead", "foundation"), choose(c, row, "lead", "foundation", "reject")
    )
    assert sorted(r.status_code for r in results) == [200, 409]
    stored = await detail(c, row)
    winner = stored["gates"][0]["decision"]
    conflict = await choose(
        c, row, "lead", "foundation", winner["decision"], winner["operation_id"]
    )
    assert conflict.status_code == 200, conflict.text
    changed = await c["client"].post(
        f"/v1/approval-requests/{row['id']}/decision",
        headers=auth("lead"),
        json={
            **{k: winner[k] for k in ("gate_id", "plan_hash", "decision", "operation_id")},
            "reason": "different",
        },
    )
    assert changed.status_code == 409
    if winner["decision"] == "approve":
        await c["jobs"].run(row["id"])
        assert (await choose(c, row, "lead", "access")).status_code == 403
    async with c["service"].connection() as conn:
        count = await (
            await conn.execute(
                "SELECT count(*) AS n FROM audit_events WHERE request_id=%s AND "
                "action='approval.decide'",
                (row["id"],),
            )
        ).fetchone()
        assert count["n"] == 1


async def test_events_cursor_scope_and_current_revocation(closed):
    c = closed
    row = await submit_auto(c)
    path = f"/v1/approval-requests/{row['id']}/events"
    assert (await c["client"].get(path, headers=auth("peer"))).status_code == 404
    assert (await c["client"].get(path, headers=auth("other"))).status_code == 404
    alien = (
        c["holder"][0]
        .auth_credentials[0]
        .model_copy(
            update={
                "tenant": "other-tenant",
                "user_id": "alien",
                "token_sha256": hashlib.sha256(b"alien").hexdigest(),
            }
        )
    )
    c["holder"][0] = c["holder"][0].model_copy(
        update={
            "auth_credentials": [*c["holder"][0].auth_credentials, alien],
        }
    )
    assert (await c["client"].get(path, headers=auth("alien"))).status_code == 404
    first = await c["client"].get(path + "?limit=1", headers=auth("emp"))
    assert first.status_code == 200 and first.json()["has_more"]
    cursor = first.json()["next_cursor"]
    rest = await c["client"].get(path + f"?after={cursor}", headers=auth("emp"))
    assert all(item["id"] > cursor for item in rest.json()["items"])
    assert "Stage Employee" not in json.dumps(first.json())
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE org_members SET active=false WHERE tenant=%s AND id='emp'", (c["tenant"],)
        )
    assert (await c["client"].get(path, headers=auth("emp"))).status_code == 403


async def test_tool_commit_lost_response_reads_receipt_before_any_retry(closed):
    c = closed
    row = await submit_auto(c)
    assert (await choose(c, row, "lead", "foundation")).status_code == 200
    lost = []

    async def lose_once(response):
        if response.request.url.path == "/v1/identity/users" and not lost:
            lost.append(True)
            raise httpx.ReadError("injected_after_real_commit")

    c["provider"].event_hooks["response"].append(lose_once)
    await c["jobs"].run(row["id"])
    middle = await detail(c, row)
    assert middle["current_gate"] == "access", middle
    calls = [
        entry
        for entry in c["store"].oplog(c["tenant"])["items"]
        if entry["operation"] == "identity.create_user" and not entry["dry_run"]
    ]
    assert len(calls) == 1 and not calls[0]["replayed"]
    assert middle["execution"]["steps"][0]["attempts"] == 1


async def test_cancel_during_committed_call_preserves_effect_and_blocks_next_step(closed):
    c = closed
    row = await submit_auto(c)
    assert (await choose(c, row, "lead", "foundation")).status_code == 200
    cancelled = []

    async def cancel_after_commit(response):
        if response.request.url.path == "/v1/identity/users" and not cancelled:
            reply = await c["client"].post(
                f"/v1/approval-requests/{row['id']}/cancel", headers=auth("emp")
            )
            assert reply.status_code == 200, reply.text
            cancelled.append(True)

    c["provider"].event_hooks["response"].append(cancel_after_commit)
    await c["jobs"].run(row["id"])
    final = await detail(c, row)
    assert final["status"] == "cancelled", final
    assert final["execution"]["steps"][0]["status"] == "succeeded"
    state = c["store"].snapshot(c["tenant"])
    assert len(state["users"]) == 1 and not state["mailboxes"] and not state["members"]


async def test_submission_decision_audit_failure_rolls_back_job_and_events(closed, monkeypatch):
    c = closed
    row = await submit_auto(c)
    original = c["service"].audit.append

    async def fail(*args, **kwargs):
        raise RuntimeError("injected_audit_failure")

    monkeypatch.setattr(c["service"].audit, "append", fail)
    with pytest.raises(RuntimeError, match="injected_audit_failure"):
        await choose(c, row, "lead", "foundation")
    monkeypatch.setattr(c["service"].audit, "append", original)
    stored = await detail(c, row)
    assert stored["gates"][0]["decision"] is None
    assert not c["store"].snapshot(c["tenant"])["users"]
    async with c["service"].connection() as conn:
        item = await (
            await conn.execute(
                "SELECT count(*) AS n FROM workflow_events WHERE request_id=%s AND "
                "event_key LIKE 'decision:%%'",
                (row["id"],),
            )
        ).fetchone()
        assert item["n"] == 0


@pytest.mark.parametrize("change", ["step", "arguments", "plan", "tenant", "expired", "legacy"])
async def test_supplier_rechecks_stage_bindings_not_just_signature(closed, change):
    c = closed
    row = await submit_auto(c)
    assert (await choose(c, row, "lead", "foundation")).status_code == 200
    captured = []

    async def record(request):
        if request.url.path == "/v1/identity/users":
            captured.append((json.loads(request.content), dict(request.headers)))

    c["provider"].event_hooks["request"].append(record)
    await c["jobs"].run(row["id"])
    payload, headers = captured[0]
    signer = CallAuthorizer("isolated-grant-secret")
    token = signer.verify(
        headers["x-caseflow-call-authorization"],
        tenant=c["tenant"],
        operation="identity.create_user",
        arguments=payload,
        idempotency_key=headers["idempotency-key"],
    )
    args = dict(
        tenant=token.tenant,
        request_id=token.request_id,
        plan_hash=token.plan_hash,
        step_id=token.step_id,
        operation=token.operation,
        arguments=payload,
        policy_version=token.policy_version,
        approved_by=token.approved_by,
        idempotency_key=token.idempotency_key,
        parent_request_id=token.parent_request_id,
        gate_id=token.gate_id,
        stage_id=token.stage_id,
        plan_version=token.plan_version,
        contract_digest=token.contract_digest,
    )
    if change == "step":
        args["step_id"] = "p1_invite"
    elif change == "arguments":
        payload = {**payload, "username": "substituted"}
        args["arguments"] = payload
    elif change == "plan":
        args["plan_hash"] = "0" * 64
    elif change == "tenant":
        args["tenant"] = "another-tenant"
    elif change == "legacy":
        args.update(plan_version=1, gate_id=None, stage_id=None, contract_digest=None)
    else:
        args["expires_at"] = 1
    before = c["store"].snapshot(c["tenant"])
    response = await c["provider"].post(
        "/v1/identity/users",
        json=payload,
        headers={
            "Authorization": "Bearer service",
            "Idempotency-Key": token.idempotency_key,
            "X-Caseflow-Call-Authorization": signer.issue(**args),
        },
    )
    assert response.status_code == 403, response.text
    assert c["store"].snapshot(c["tenant"]) == before


async def test_role_removal_and_no_actual_leader_keep_pending_assignment(closed):
    c = closed
    identities = [
        item.model_copy(update={"role": "employee", "roles": []})
        if item.user_id == "lead"
        else item
        for item in c["holder"][0].auth_credentials
    ]
    c["holder"][0] = c["holder"][0].model_copy(update={"auth_credentials": identities})
    row = await submit_auto(c)
    assert row["status"] == "pending_assignment" and row["candidate_ids"] == []
    assert (await choose(c, row, "admin", "foundation")).status_code == 403
    await c["jobs"].run(row["id"])
    assert not c["store"].snapshot(c["tenant"])["users"]


async def test_opa_outage_blocks_decision_and_execution_without_writes(closed):
    c = closed
    row = await submit_auto(c)
    c["policy"]._client.base_url = httpx.URL("http://127.0.0.1:1")
    denied = await choose(c, row, "lead", "foundation")
    assert denied.status_code in {403, 503}
    assert not c["store"].snapshot(c["tenant"])["users"]


async def test_runtime_revocation_after_first_effect_blocks_next_step(closed):
    c = closed
    row = await submit_auto(c)
    operation_id = str(uuid4())
    assert (
        await choose(c, row, "lead", "foundation", operation_id=operation_id)
    ).status_code == 200
    revoked = []

    async def revoke(response):
        if response.request.url.path == "/v1/identity/users" and not revoked:
            async with c["service"].connection() as conn:
                await conn.execute(
                    "UPDATE org_members SET active=false WHERE tenant=%s AND id='lead'",
                    (c["tenant"],),
                )
            revoked.append(True)

    c["provider"].event_hooks["response"].append(revoke)
    await c["jobs"].run(row["id"])
    assert (await detail(c, row))["status"] == "blocked"
    assert (
        await choose(c, row, "lead", "foundation", operation_id=operation_id)
    ).status_code == 403
    state = c["store"].snapshot(c["tenant"])
    assert len(state["users"]) == 1 and not state["mailboxes"]


async def test_expiry_after_response_loss_still_confirms_original_effect(closed):
    c = closed
    row = await submit_auto(c)
    assert (await choose(c, row, "lead", "foundation")).status_code == 200
    expired = []

    async def expire_and_lose(response):
        if response.request.url.path == "/v1/identity/users" and not expired:
            async with c["service"].connection() as conn:
                await conn.execute(
                    "UPDATE approval_gates SET expires_at=now()-interval '1 second' "
                    "WHERE request_id=%s AND gate_id='foundation'",
                    (row["id"],),
                )
            expired.append(True)
            raise httpx.ReadError("injected_after_commit_and_expiry")

    c["provider"].event_hooks["response"].append(expire_and_lose)
    await c["jobs"].run(row["id"])
    final = await detail(c, row)
    assert final["status"] == "blocked", final
    assert final["execution"]["steps"][0]["status"] == "succeeded"
    assert not final["execution"]["steps"][0]["outcome_unknown"]
    state = c["store"].snapshot(c["tenant"])
    assert len(state["users"]) == 1 and not state["mailboxes"]
    writes = [
        e
        for e in c["store"].oplog(c["tenant"])["items"]
        if e["operation"] == "identity.create_user" and not e["dry_run"]
    ]
    assert len(writes) == 1


async def test_automation_submission_audit_failure_leaves_no_new_intent(closed, monkeypatch):
    c = closed
    body = await auto_body(c)
    key = str(uuid4())

    async def fail(*args, **kwargs):
        raise RuntimeError("injected_p2_submit_audit_failure")

    monkeypatch.setattr(c["service"].audit, "append", fail)
    with pytest.raises(RuntimeError, match="injected_p2_submit_audit_failure"):
        await submit_legacy_v2(c, body, key=key)
    async with c["service"].connection() as conn:
        count = await (
            await conn.execute(
                "SELECT count(*) AS n FROM approval_requests WHERE tenant=%s AND creation_key=%s",
                (c["tenant"], key),
            )
        ).fetchone()
        assert count["n"] == 0
        for table in ("approval_gates", "background_jobs", "workflow_events"):
            count = await (
                await conn.execute(
                    f"SELECT count(*) AS n FROM {table} WHERE tenant=%s", (c["tenant"],)
                )
            ).fetchone()
            assert count["n"] == 0
