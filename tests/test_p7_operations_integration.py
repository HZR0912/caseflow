"""Business command atomicity/replay; PostgreSQL, OPA and real supplier transactions."""

import asyncio
from datetime import datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from core.errors import ApprovalError
from core.procurement import operations, refunds, supplier

from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401
from tests.test_p7_completion_integration import post, purchased_unassigned
from tests.test_p7_procurement_integration import decide, detail, drive, ledger, quote, submit
from tests.test_p7_procurement_integration import procurement as procurement

pytestmark = pytest.mark.integration


async def replacement_body(c):
    q = (await quote(c, "ci-seat", 1)).json()
    return {
        "text": "重新确认工具",
        "purpose": "修订同一需求",
        "expected_total_cents": 5500,
        "lines": [{"item_id": "ci-seat", "quantity": 1, "quote": q["quote"]}],
    }


async def queued(c):
    row = (await submit(c, [("ci-seat", 1)], expected=5500)).json()
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).status_code == 200
    return row


async def facts(c, parent):
    await ledger(c)  # Initialize the real account before taking the comparison snapshot.
    async with c["service"].connection() as conn:
        result = {}
        for name, sql, args in [
            ("parent", "SELECT * FROM approval_requests WHERE id=%s", (parent,)),
            (
                "gates",
                "SELECT * FROM approval_gates WHERE request_id=%s ORDER BY ordinal",
                (parent,),
            ),
            (
                "requests",
                "SELECT id FROM approval_requests WHERE tenant=%s ORDER BY id",
                (c["tenant"],),
            ),
            (
                "operations",
                "SELECT * FROM procurement_operations WHERE tenant=%s ORDER BY id",
                (c["tenant"],),
            ),
            (
                "relations",
                "SELECT * FROM procurement_revisions WHERE tenant=%s ORDER BY request_id",
                (c["tenant"],),
            ),
            (
                "audit",
                "SELECT id,entry_hash FROM audit_events WHERE tenant=%s ORDER BY id",
                (c["tenant"],),
            ),
            ("events", "SELECT * FROM workflow_events WHERE tenant=%s ORDER BY id", (c["tenant"],)),
            (
                "receipts",
                "SELECT key,status_code,response FROM mockcorp_receipts "
                "WHERE tenant=%s ORDER BY key",
                (c["tenant"],),
            ),
        ]:
            result[name] = await (await conn.execute(sql, args)).fetchall()
    result["supplier"] = c["store"].snapshot(c["tenant"])
    result["ledger"] = await ledger(c)
    return result


async def finish(c, row):
    current = await detail(c, row["id"])
    state = current["status"]
    for gate in current["gates"]:
        if gate["decision"]:
            state = await drive(c, row["id"])
            continue
        signer = "finance" if gate["gate_id"] == "finance" else "lead"
        r = await decide(c, row["id"], row["plan_hash"], gate["gate_id"], signer)
        assert r.status_code == 200, r.text
        state = await drive(c, row["id"])
    assert state == "succeeded", await detail(c, row["id"])


@pytest.mark.parametrize("fault", ["total", "expired", "tampered", "assignee", "supplier"])
async def test_invalid_revision_keeps_parent_grant_and_all_facts(procurement, monkeypatch, fault):
    c = procurement
    row = await queued(c)
    body = await replacement_body(c)
    before = await facts(c, row["id"])
    with monkeypatch.context() as patch:
        if fault == "total":
            body["expected_total_cents"] += 1
        elif fault == "expired":
            from apps.mockcorp import procurement as source

            now = source.time.time
            patch.setattr(source.time, "time", lambda: now() + 1000)
        elif fault == "tampered":
            body["lines"][0]["quote"] += "forged"
        elif fault == "assignee":
            body["lines"][0]["assignee_ids"] = ["peer"]
        else:

            async def unavailable(*args, **kwargs):
                raise ApprovalError(503, "procurement_supplier_unavailable")

            patch.setattr(supplier, "confirm_quote", unavailable)
        response = await post(c, f"/v1/procurement/requests/{row['id']}/revise", body)
        assert response.status_code == (
            503 if fault == "supplier" else 403 if fault == "assignee" else 409
        ), response.text
    assert await facts(c, row["id"]) == before
    assert await drive(c, row["id"]) == "succeeded"
    state = c["store"].snapshot(c["tenant"])
    assert len(state["orders"]) == len(state["seats"]) == 1 and state["balance_cents"] == 9994500


@pytest.mark.parametrize("fault", ["persist", "link", "audit"])
async def test_revision_transaction_rolls_back_every_precommit_failure(
    procurement, monkeypatch, fault
):
    c = procurement
    row = await queued(c)
    body, key = await replacement_body(c), str(uuid4())
    before = await facts(c, row["id"])
    with monkeypatch.context() as patch:
        target, name = (
            (c["service"], "persist_prepared")
            if fault == "persist"
            else ((operations, "link") if fault == "link" else (c["service"].audit, "append"))
        )
        original = getattr(target, name)

        async def fail(*args, **kwargs):
            result = await original(*args, **kwargs)
            if fault != "audit" or args[3] == "procurement.revise":
                raise RuntimeError("injected_precommit_failure")
            return result

        patch.setattr(target, name, fail)
        with pytest.raises(RuntimeError, match="injected_precommit_failure"):
            await post(c, f"/v1/procurement/requests/{row['id']}/revise", body, key=key)
    assert await facts(c, row["id"]) == before
    response = await post(c, f"/v1/procurement/requests/{row['id']}/revise", body, key=key)
    assert response.status_code == 200, response.text
    new = response.json()
    after = await facts(c, row["id"])
    assert after["parent"][0]["status"] == "cancelled"
    assert all(g["revoked_at"] for g in after["gates"])
    assert all(g["decision"] is None for g in new["gates"])
    assert len(after["operations"]) == len(after["relations"]) == 1
    assert after["supplier"] == before["supplier"] and after["ledger"] == before["ledger"]
    assert len(after["audit"]) == len(before["audit"]) + 2
    await finish(c, new)


@pytest.mark.parametrize("same_key", [True, False])
async def test_concurrent_revisions_have_one_successor(procurement, same_key):
    c = procurement
    row = await queued(c)
    body, key = await replacement_body(c), str(uuid4())
    keys = [key, key if same_key else str(uuid4())]
    path = f"/v1/procurement/requests/{row['id']}/revise"
    results = await asyncio.gather(*(post(c, path, body, key=k) for k in keys))
    success = next(r.json() for r in results if r.status_code == 200)
    for k, result in zip(keys, results, strict=True):
        if result.status_code == 409:
            result = await post(c, path, body, key=k)
        assert result.status_code == (
            200
            if same_key
            or k == keys[results.index(next(r for r in results if r.status_code == 200))]
            else 409
        ), result.text
        if result.status_code == 200:
            assert result.json()["id"] == success["id"]
    current = await facts(c, row["id"])
    assert len(current["relations"]) == len(current["operations"]) == 1
    assert len(current["requests"]) == 2 and not current["supplier"]["orders"]
    assert current["parent"][0]["plan_hash"] == row["plan_hash"]
    assert all(g["revoked_at"] for g in current["gates"])
    await finish(c, success)


async def test_revision_key_binds_parent_kind_and_full_payload(procurement):
    c = procurement
    row = await queued(c)
    other = (await submit(c, [("ci-seat", 1)], expected=5500)).json()
    body, key = await replacement_body(c), str(uuid4())
    path = f"/v1/procurement/requests/{row['id']}/revise"
    created = await post(c, path, body, key=key)
    assert created.status_code == 200, created.text
    before = await facts(c, row["id"])
    for route, changed in [
        (path, {**body, "purpose": "different"}),
        (f"/v1/procurement/requests/{other['id']}/revise", body),
        (
            f"/v1/procurement/requests/{row['id']}/refunds",
            {"order_id": "none", "amount_cents": 1, "reason": "different kind"},
        ),
    ]:
        rejected = await post(c, route, changed, key=key)
        assert (
            rejected.status_code == 409
            and rejected.json()["detail"] == "procurement_operation_key_conflict"
        )
    assert await facts(c, row["id"]) == before
    # The original ordinary-create key cannot be converted into a self revision.
    async with c["service"].connection() as conn:
        original = await c["service"].row(conn, other["id"], c["subjects"]["emp"])
    conflict = await post(
        c, f"/v1/procurement/requests/{other['id']}/revise", body, key=original["creation_key"]
    )
    assert (
        conflict.status_code == 409
        and conflict.json()["detail"] == "procurement_operation_key_conflict"
    )
    assert (await detail(c, other["id"]))["status"] == "awaiting_approval"


async def test_worker_cannot_execute_parent_while_revision_is_uncommitted(procurement, monkeypatch):
    c = procurement
    row = await queued(c)
    body = await replacement_body(c)
    ready, release = asyncio.Event(), asyncio.Event()
    original = c["service"].persist_prepared

    async def pause(*args, **kwargs):
        result = await original(*args, **kwargs)
        ready.set()
        await asyncio.wait_for(release.wait(), 20)
        return result

    monkeypatch.setattr(c["service"], "persist_prepared", pause)
    task = asyncio.create_task(post(c, f"/v1/procurement/requests/{row['id']}/revise", body))
    try:
        await asyncio.wait_for(ready.wait(), 20)
        await c["jobs"].run(row["id"])
        interim = await facts(c, row["id"])
        assert interim["parent"][0]["status"] == "queued"
        assert not interim["operations"] and len(interim["requests"]) == 1
        assert not interim["supplier"]["orders"]
    finally:
        release.set()
    response = await task
    assert response.status_code == 200, response.text
    await c["jobs"].run(row["id"])
    assert not c["store"].snapshot(c["tenant"])["orders"]
    await finish(c, response.json())


async def test_revision_after_worker_wins_cannot_rebuy_an_already_paid_item(procurement):
    c = procurement
    parent = await queued(c)
    await finish(c, parent)
    before = await facts(c, parent["id"])
    body = await replacement_body(c)
    rejected = await post(
        c,
        f"/v1/procurement/requests/{parent['id']}/revise",
        body,
        key=str(uuid4()),
    )
    assert rejected.status_code == 409
    assert rejected.json()["detail"] == "procurement_paid_item_requires_original_license_reuse"
    assert await facts(c, parent["id"]) == before
    state = before["supplier"]
    assert len(state["orders"]) == len(state["seats"]) == 1
    assert state["balance_cents"] == before["ledger"]["journal_total_cents"] == 9994500


@pytest.mark.parametrize("amount", [6000, 11000])
async def test_refund_replay_survives_completion_window_and_full_envelope(
    procurement, monkeypatch, amount
):
    c = procurement
    parent, oid = await purchased_unassigned(c)
    body, key = (
        {
            "order_id": oid,
            "amount_cents": amount,
            "reason": "未开通退款",
            "followups": ["核对原订单"],
        },
        str(uuid4()),
    )
    path = f"/v1/procurement/requests/{parent['id']}/refunds"
    response = await post(c, path, body, key=key)
    assert response.status_code == 200, response.text
    row = response.json()
    await finish(c, row)
    before = await facts(c, parent["id"])

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=8)

    monkeypatch.setattr(refunds, "datetime", Later)
    replay = await post(c, path, body, key=key)
    assert replay.status_code == 200 and replay.json()["id"] == row["id"]
    assert replay.json()["status"] == "succeeded"
    for field, value in [("amount_cents", amount - 1), ("reason", "different"), ("followups", [])]:
        mismatch = await post(c, path, {**body, field: value}, key=key)
        assert (
            mismatch.status_code == 409
            and mismatch.json()["detail"] == "procurement_operation_key_conflict"
        )
    assert await facts(c, parent["id"]) == before
    state = before["supplier"]
    assert len(state["refunds"]) == 1 and not state["seats"]
    assert state["balance_cents"] == before["ledger"]["journal_total_cents"] == 9989000 + amount
    assert row["snapshot"]["procurement"]["refund"]["payment_receipt_key"]
    assert len([e for e in before["ledger"]["items"] if e["entry_type"] == "refund"]) == 1


async def test_refund_replay_after_later_partial_refund_and_other_parent(procurement):
    c = procurement
    parent, oid = await purchased_unassigned(c)
    path = f"/v1/procurement/requests/{parent['id']}/refunds"
    body, key = {"order_id": oid, "amount_cents": 6000, "reason": "第一笔退款"}, str(uuid4())
    first = (await post(c, path, body, key=key)).json()
    await finish(c, first)
    second = await post(c, path, {**body, "amount_cents": 5000, "reason": "剩余退款"})
    assert second.status_code == 200, second.text
    await finish(c, second.json())
    replay = await post(c, path, body, key=key)
    assert replay.status_code == 200 and replay.json()["id"] == first["id"]
    assert (await post(c, path, {**body, "amount_cents": 1})).json()[
        "detail"
    ] == "refund_exceeds_payment"
    other = (await submit(c, [("observability-seat", 1)], expected=75000)).json()
    before = await facts(c, parent["id"])
    wrong = await post(c, f"/v1/procurement/requests/{other['id']}/refunds", body, key=key)
    assert (
        wrong.status_code == 409 and wrong.json()["detail"] == "procurement_operation_key_conflict"
    )
    assert await facts(c, parent["id"]) == before
    assert len(before["relations"]) == 2 and len(before["supplier"]["refunds"]) == 2
    assert (
        before["supplier"]["balance_cents"] == before["ledger"]["journal_total_cents"] == 10000000
    )


async def test_manual_refund_business_key_cannot_switch_to_automatic(procurement, monkeypatch):
    c = procurement
    parent, oid = await purchased_unassigned(c)
    path = f"/v1/procurement/requests/{parent['id']}/refunds"
    body, key = {"order_id": oid, "amount_cents": 11000, "reason": "超窗人工退款"}, str(uuid4())

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=8)

    with monkeypatch.context() as patch:
        patch.setattr(refunds, "datetime", Later)
        first = await post(c, path, body, key=key)
    assert first.status_code == 200 and first.json()["status"] == "manual_review_required"
    before = await facts(c, parent["id"])
    repeat = await post(c, path, body, key=key)
    assert repeat.status_code == 200 and repeat.json()["id"] == first.json()["id"]
    assert (
        repeat.json()["status"] == "manual_review_required"
        and repeat.json()["owner_id"] == "finance"
    )
    assert (await post(c, path, {**body, "reason": "changed"}, key=key)).status_code == 409
    assert await facts(c, parent["id"]) == before
    assert not before["supplier"]["refunds"] and before["ledger"]["journal_total_cents"] == 9989000


async def test_concurrent_refund_same_key_and_revoked_identity(procurement):
    c = procurement
    parent, oid = await purchased_unassigned(c)
    path = f"/v1/procurement/requests/{parent['id']}/refunds"
    body, key = {"order_id": oid, "amount_cents": 11000, "reason": "并发重试"}, str(uuid4())
    responses = await asyncio.gather(*(post(c, path, body, key=key) for _ in range(2)))
    successful = [r.json() for r in responses if r.status_code == 200]
    assert successful
    retry = await post(c, path, body, key=key)
    assert retry.status_code == 200 and all(r["id"] == retry.json()["id"] for r in successful)
    await finish(c, retry.json())
    before = await facts(c, parent["id"])
    settings = c["holder"][0]
    c["holder"][0] = settings.model_copy(
        update={
            "auth_credentials": [
                i.model_copy(update={"active": False}) if i.user_id == "emp" else i
                for i in settings.auth_credentials
            ]
        }
    )
    denied = await post(c, path, body, key=key)
    assert denied.status_code in {401, 403}, denied.text
    assert len(before["operations"]) == 1 and len(before["supplier"]["refunds"]) == 1
    assert c["store"].snapshot(c["tenant"]) == before["supplier"]


@pytest.mark.parametrize("kind", ["revise", "refund"])
@pytest.mark.parametrize("boundary", ["before_commit", "after_commit"])
async def test_api_process_exit_recovers_operation_at_transaction_boundary(
    procurement, kind, boundary, tmp_path
):
    from tests.p7_browser_acceptance import ProcurementApplication

    c = procurement
    live = ProcurementApplication(c)
    key = str(uuid4())
    marker = tmp_path / f"{kind}-{boundary}.txt"
    try:
        await live.start_supplier()
        if kind == "revise":
            parent = await queued(c)
            body = await replacement_body(c)
            path = f"/v1/procurement/requests/{parent['id']}/revise"
        else:
            parent, order_id = await purchased_unassigned(c)
            body = {"order_id": order_id, "amount_cents": 5000, "reason": "进程退出边界退款"}
            path = f"/v1/procurement/requests/{parent['id']}/refunds"
        before = await facts(c, parent["id"])
        expected_id = operations.operation_id(c["subjects"]["emp"], key)
        live.env.update(
            {
                "CASEFLOW_P7_API_MODE": boundary,
                "CASEFLOW_P7_API_MARKER": str(marker),
                "CASEFLOW_P7_API_REQUEST_ID": expected_id,
                "CASEFLOW_P7_API_PORT": str(live.port),
            }
        )
        api_process = live.spawn(
            f"api-{kind}-{boundary}",
            "import runpy; runpy.run_module('tests.p7_api_process', run_name='__main__')",
        )
        async with httpx.AsyncClient(base_url=live.url, timeout=None) as client:
            for _ in range(300):
                if api_process.poll() is not None:
                    pytest.fail(f"P7 API process exited before ready; inspect {live.output}")
                try:
                    health = await client.get("/healthz", timeout=0.2)
                    if health.status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.1)
            else:
                pytest.fail(f"P7 API process did not start; inspect {live.output}")

            response_task = asyncio.create_task(
                client.post(path, json=body, headers={**auth("emp"), "Idempotency-Key": key})
            )
            for _ in range(600):
                if marker.exists():
                    break
                if api_process.poll() is not None:
                    pytest.fail(f"P7 API exited before boundary marker; inspect {live.output}")
                await asyncio.sleep(0.1)
            else:
                pytest.fail(f"P7 API did not reach {boundary}; inspect {live.output}")

            assert not response_task.done(), "API response escaped the injected transaction barrier"
            api_process.kill()
            await asyncio.to_thread(api_process.wait, 10)
            try:
                interrupted_response = await response_task
            except httpx.HTTPError:
                interrupted_status = None
            else:
                interrupted_status = interrupted_response.status_code
            assert interrupted_status is None or interrupted_status >= 500, (
                "terminated API returned a business response",
                interrupted_status,
            )

            if boundary == "before_commit":
                assert await facts(c, parent["id"]) == before
            else:
                committed = await facts(c, parent["id"])
                assert len(committed["operations"]) == 1
                assert len(committed["relations"]) == 1
                assert committed["supplier"] == before["supplier"]
                assert committed["ledger"] == before["ledger"]

        replay = await post(c, path, body, key=key)
        assert replay.status_code == 200, replay.text
        assert replay.json()["id"] == expected_id
        after = await facts(c, parent["id"])
        assert len(after["operations"]) == len(after["relations"]) == 1
        assert len(after["requests"]) == len(before["requests"]) + 1
        assert after["supplier"] == before["supplier"]
        assert after["ledger"] == before["ledger"]
        assert len(after["audit"]) == len(before["audit"]) + 2
        await finish(c, replay.json())
        complete = await facts(c, parent["id"])
        if kind == "revise":
            assert complete["parent"][0]["status"] == "cancelled"
            assert len(complete["supplier"]["orders"]) == 1
            assert not complete["supplier"]["refunds"]
        else:
            assert len(complete["supplier"]["orders"]) == 1
            assert len(complete["supplier"]["refunds"]) == 1
            assert len([e for e in complete["ledger"]["items"] if e["entry_type"] == "refund"]) == 1
        live.report(
            {
                "result": "passed",
                "kind": kind,
                "boundary": boundary,
                "operation_id": expected_id,
                "recovered_id": replay.json()["id"],
                "operation_rows": len(complete["operations"]),
                "relations": len(complete["relations"]),
                "transport": "separate real FastAPI process + PostgreSQL + OPA + supplier HTTP",
            }
        )
    finally:
        await live.close()
