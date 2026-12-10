"""Financial review signatures and holds on real paid orders."""

from uuid import uuid4

import httpx
import pytest
from apps.mockcorp.service import MockCorp
from core.assets.contracts import InventoryRequest
from core.assets.service import InventoryService
from core.assets.workflow import prepare_seat_stop, submit_seat_stop
from core.graph.approval_service import digest
from core.procurement import refunds
from core.tools.grant import CallAuthorizer
from core.tools.mcp_gateway import McpToolGateway

from tests.test_aftercare_asset_contract import paid_seat
from tests.test_aftercare_rebind_intake import aftercare  # noqa: F401
from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401
from tests.test_p7_completion_integration import post, purchased_unassigned
from tests.test_p7_procurement_integration import decide, drive, ledger
from tests.test_p7_procurement_integration import procurement as procurement

pytestmark = pytest.mark.integration


async def review_case(c, *, owner="finance", requester="emp"):
    parent, oid = await purchased_unassigned(c)
    case, review = uuid4(), str(uuid4())
    async with c["service"].connection() as conn, conn.transaction():
        paid = await refunds.original(conn, c["tenant"], oid)
        await conn.execute(
            "INSERT INTO procurement_manual_reviews(id,tenant,request_id,order_id,amount_cents,"
            "requester,owner_id,reason,business_reason) VALUES(%s,%s,%s,%s,5500,%s,%s,%s,%s)",
            (review, c["tenant"], parent["id"], oid, requester, owner, "manual", "refund"),
        )
        await conn.execute(
            "INSERT INTO procurement_seat_refund_cases(id,tenant,source_request_id,order_id,"
            "requester,business_key,input_hash,reason,payment_receipt_key,source_plan_hash,"
            "seat_units,cap_cents,status,review_id) "
            "VALUES(%s,%s,%s,%s,%s,%s,'test','refund',%s,%s,1,5500,'manual_review_required',%s)",
            (
                case,
                c["tenant"],
                parent["id"],
                oid,
                requester,
                uuid4(),
                paid["key"],
                parent["plan_hash"],
                review,
            ),
        )
        await conn.execute(
            "INSERT INTO procurement_seat_refund_claims(case_id,tenant,order_id,units) "
            "VALUES(%s,%s,%s,1)",
            (case, c["tenant"], oid),
        )
    return case, review, parent, oid


async def test_approve_and_replay(procurement):
    c = procurement
    case, review, _parent, _oid = await review_case(c)
    path = f"/v1/procurement/manual-reviews/{review}/resolve"
    body = {"expected_version": 1, "decision": "approve", "amount_cents": 5000, "reason": "checked"}
    for actor in ("lead", "emp", "limited"):
        assert (await post(c, path, body, who=actor)).status_code == 403
    assert (await post(c, path, {**body, "amount_cents": 5501}, who="finance")).status_code == 409
    key = str(uuid4())
    approved = await post(c, path, body, who="finance", key=key)
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
    assert approved.json()["version"] == 2
    rid = approved.json()["execution_request_id"]
    assert rid
    assert not c["store"].snapshot(c["tenant"])["refunds"]
    replay = await post(c, path, body, who="finance", key=key)
    assert replay.status_code == 200 and replay.json() == approved.json()
    assert (await post(c, path, body, who="finance")).status_code == 409
    async with c["service"].connection() as conn:
        row = await c["service"].row(conn, rid, c["subjects"]["emp"])
        proof = row["snapshot"]["procurement"]["refund"]
        assert proof["policy"] == "seat_refund_b2" and proof["proof"]["case_id"] == str(case)
        await refunds.verify(conn, row)
    settings = c["holder"][0]
    credentials = [
        i.model_copy(update={"approval_limit_cents": 0}) if i.user_id == "finance" else i
        for i in settings.auth_credentials
    ]
    c["holder"][0] = settings.model_copy(update={"auth_credentials": credentials})
    assert (await post(c, path, body, who="finance", key=key)).status_code == 403


async def test_review_policy_rechecks_drift_without_holding_inventory(procurement, monkeypatch):
    c = procurement
    _, review, _, _ = await review_case(c)
    service, tenant = c["service"], c["tenant"]
    real_authorize = service.policy.authorize
    policy_calls = []

    async def observe(query):
        if query.action in {"approval.read", "procurement.manual_review.resolve"}:
            async with service.connection() as conn, conn.transaction():
                await conn.execute(
                    "SELECT tenant FROM mockcorp_state WHERE tenant=%s FOR UPDATE NOWAIT", (tenant,)
                )
                if query.action == "procurement.manual_review.resolve":
                    policy_calls.append(query.action)
                    if len(policy_calls) == 1:
                        await conn.execute(
                            "UPDATE procurement_manual_reviews SET version=version+1 WHERE id=%s",
                            (review,),
                        )
        return await real_authorize(query)

    monkeypatch.setattr(service.policy, "authorize", observe)
    path = f"/v1/procurement/manual-reviews/{review}/resolve"
    body = {"expected_version": 1, "decision": "reject", "reason": "checked"}
    rejected = await post(c, path, body, who="finance")
    assert rejected.status_code == 409, rejected.text
    assert len(policy_calls) == 2
    updated = await post(c, path, {**body, "expected_version": 2}, who="finance")
    assert updated.is_success and updated.json()["version"] == 3


async def test_reject_releases_only_held_units(procurement):
    c = procurement
    case, review, _parent, _oid = await review_case(c)
    path = f"/v1/procurement/manual-reviews/{review}/resolve"
    body = {"expected_version": 1, "decision": "reject", "reason": "not eligible"}
    key = str(uuid4())
    reply = await post(c, path, body, who="finance", key=key)
    assert reply.status_code == 200, reply.text
    assert reply.json()["status"] == "rejected" and reply.json()["execution_request_id"] is None
    assert (await post(c, path, body, who="finance", key=key)).json() == reply.json()
    async with c["service"].connection() as conn:
        claims = await (
            await conn.execute(
                "SELECT state FROM procurement_seat_refund_claims WHERE case_id=%s",
                (case,),
            )
        ).fetchall()
    assert claims == [{"state": "released"}]
    assert not c["store"].snapshot(c["tenant"])["refunds"]


async def test_self_review_denied(procurement):
    c = procurement
    _, review, _, _ = await review_case(c, requester="finance")
    response = await post(
        c,
        f"/v1/procurement/manual-reviews/{review}/resolve",
        {"expected_version": 1, "decision": "reject", "reason": "self"},
        who="finance",
    )
    assert response.status_code == 403


async def stopped_case(c):
    parent, seat, order = await paid_seat(c)
    svc, tenant = c["service"], c["tenant"]
    handler = svc.current_subject("finance", tenant)
    inventory = InventoryService(
        svc, "isolated-grant-secret", "http://provider", client=c["provider"]
    )
    snapshot = await inventory.create(handler, InventoryRequest(person_id="emp"), "Bearer finance")
    [resource] = [
        r for r in snapshot.systems["money"].items if r.id == "user_binding:" + seat["id"]
    ]
    case, review = uuid4(), str(uuid4())
    async with svc.session() as (conn, _), conn.transaction():
        await conn.execute(
            "SELECT tenant FROM mockcorp_state WHERE tenant=%s FOR UPDATE", (tenant,)
        )
        run = await (
            await conn.execute(
                "SELECT journal FROM execution_runs WHERE request_id=%s",
                (parent["id"],),
            )
        ).fetchone()
        keys = {e["operation"]: e["key"] for e in run["journal"]["steps"]}
        selection = dict(
            request_id=parent["id"],
            requester="emp",
            order_id=order["id"],
            seat_id=seat["id"],
            item_id=seat["item"],
            department_id="front",
            holder_person_id="emp",
            reason="Stop seat",
            resource_version=resource.version,
            source_plan_hash=parent["plan_hash"],
            payment_receipt_key=keys["money.create_order"],
            delivery_receipt_key=keys["money.bind_seat"],
            delivery_request_id=parent["id"],
        )
        await conn.execute(
            "INSERT INTO procurement_seat_refund_cases(id,tenant,source_request_id,order_id,"
            "requester,business_key,input_hash,reason,payment_receipt_key,source_plan_hash,"
            "seat_units,cap_cents,status) "
            "VALUES(%s,%s,%s,%s,'emp',%s,%s,%s,%s,%s,1,5500,'pending_stop')",
            (
                case,
                tenant,
                parent["id"],
                order["id"],
                uuid4(),
                digest(selection),
                selection["reason"],
                keys["money.create_order"],
                parent["plan_hash"],
            ),
        )
        claim = await (
            await conn.execute(
                "INSERT INTO procurement_seat_refund_claims(case_id,tenant,order_id,seat_id,units) "
                "VALUES(%s,%s,%s,%s,1) RETURNING id",
                (case, tenant, order["id"], seat["id"]),
            )
        ).fetchone()
        bound = svc.on_connection(conn)
        prepared = await prepare_seat_stop(
            bound,
            handler,
            case_id=str(case),
            claim_id=claim["id"],
            snapshot_id=snapshot.id,
            selection=selection,
        )
        stop = await submit_seat_stop(
            bound, handler, case_id=str(case), claim_id=claim["id"], prepared=prepared
        )
    signed = await decide(c, stop["id"], stop["plan_hash"], "access", "lead")
    assert signed.is_success, signed.text
    gateway = c["jobs"].gateway_factory
    c["jobs"].gateway_factory = lambda settings, _: McpToolGateway(
        settings,
        "Bearer service",
        authorizer=CallAuthorizer("isolated-grant-secret"),
    )
    try:
        assert await drive(c, stop["id"]) == "succeeded"
    finally:
        c["jobs"].gateway_factory = gateway
    async with svc.connection() as conn, conn.transaction():
        claim = await (
            await conn.execute(
                "SELECT stop_receipt_key FROM procurement_seat_refund_claims WHERE id=%s",
                (claim["id"],),
            )
        ).fetchone()
        assert claim["stop_receipt_key"]
        # Emulate only the intake handoff until B-Chat can create the review.
        await conn.execute(
            "INSERT INTO procurement_manual_reviews(id,tenant,request_id,order_id,amount_cents,"
            "requester,owner_id,reason,business_reason) "
            "VALUES(%s,%s,%s,%s,5500,'emp','finance','stopped seat','Refund stopped seat')",
            (review, tenant, parent["id"], order["id"]),
        )
        await conn.execute(
            "UPDATE procurement_seat_refund_cases SET status='manual_review_required',review_id=%s "
            "WHERE id=%s",
            (review, case),
        )
    return case, review, order["id"], seat["id"], stop["id"], claim["stop_receipt_key"]


async def test_b2_stopped_seat_settles_once(aftercare):  # noqa: F811
    c = aftercare
    case, review, order, seat, stop, stop_key = await stopped_case(c)
    tenant, service = c["tenant"], c["service"]
    state = c["store"].snapshot(tenant)
    assert state["seats"][seat]["active"] is False and not state["refunds"]
    path = f"/v1/procurement/manual-reviews/{review}/resolve"
    body = {
        "expected_version": 1,
        "decision": "approve",
        "amount_cents": 4800,
        "reason": "verified",
    }
    resolve_key = str(uuid4())
    reply = await post(c, path, body, who="finance", key=resolve_key)
    assert reply.is_success, reply.text
    rid = reply.json()["execution_request_id"]
    async with service.connection() as conn:
        row = await service.row(conn, rid, c["subjects"]["emp"])
    plan = row["plan_hash"]
    proof = row["snapshot"]["procurement"]["refund"]["proof"]
    assert proof["cap_cents"] == 5500 and proof["amount_cents"] == 4800
    assert proof["seats"] == [
        {"seat_id": seat, "asset_request_id": stop, "stop_receipt_key": stop_key}
    ]
    assert not c["store"].snapshot(tenant)["refunds"]
    assert (await decide(c, rid, plan, "procurement", "finance")).status_code == 403
    lead = await decide(c, rid, plan, "procurement", "lead")
    assert lead.is_success, lead.text
    assert await drive(c, rid) == "awaiting_approval"
    for actor in ("lead", "emp"):
        assert (await decide(c, rid, plan, "finance", actor)).status_code == 403
    approved = await decide(c, rid, plan, "finance", "finance")
    assert approved.is_success, approved.text
    refund_calls = []

    async def lose_commit_response(response):
        if response.request.url.path == "/v1/money/refunds":
            refund_calls.append(response.request.headers["Idempotency-Key"])
            if len(refund_calls) == 1 and response.is_success:
                raise httpx.ReadTimeout("test: B2 commit response lost", request=response.request)

    c["provider"].event_hooks["response"].append(lose_commit_response)
    assert await drive(c, rid) == "succeeded"
    assert await drive(c, rid) == "succeeded"
    async with service.connection() as conn:
        saved = await (
            await conn.execute(
                "SELECT c.status,q.state,q.stop_receipt_key,r.journal "
                "FROM procurement_seat_refund_cases c "
                "JOIN procurement_seat_refund_claims q ON q.case_id=c.id "
                "JOIN execution_runs r ON r.request_id=c.refund_request_id WHERE c.id=%s",
                (case,),
            )
        ).fetchone()
        assert (saved["status"], saved["state"], saved["stop_receipt_key"]) == (
            "refunded",
            "refunded",
            stop_key,
        )
        [step] = saved["journal"]["steps"]
        [receipt] = await (
            await conn.execute(
                "SELECT key,response FROM mockcorp_receipts WHERE tenant=%s AND status_code=201 "
                "AND response->>'operation'='money.refund'",
                (tenant,),
            )
        ).fetchall()
        assert receipt["key"] == step["key"] and refund_calls == [step["key"]]
        assert receipt["response"]["result"]["seat_ids"] == [seat]
    frozen = service.cipher.open(row["execution_payload"], tenant, rid)
    [refund_step] = frozen.steps
    money = MockCorp(c["store"], c["store"].settings)
    replay = money.execute(tenant, refund_step.operation, refund_step.arguments, key=step["key"])
    assert replay.status == 201 and replay.headers["Idempotency-Replayed"] == "true"
    assert replay.body == receipt["response"]
    assert (await post(c, path, body, who="finance", key=resolve_key)).json() == reply.json()
    state = c["store"].snapshot(tenant)
    assert state["orders"][order]["refunded_seat_ids"] == [seat]
    assert state["orders"][order]["refunded_cents"] == 4800
    assert len(state["refunds"]) == 1 and state["seats"][seat]["active"] is False
    credits = [r for r in (await ledger(c))["items"] if r["entry_type"] == "refund"]
    assert [r["amount_cents"] for r in credits] == [4800]


@pytest.mark.parametrize("fault", ["fingerprint", "diff", "result_version", "approval"])
async def test_b2_rejects_tampered_stop_evidence(aftercare, fault):  # noqa: F811
    c = aftercare
    case, review, _, _, stop, stop_key = await stopped_case(c)
    tenant = c["tenant"]
    async with c["service"].connection() as conn, conn.transaction():
        if fault == "approval":
            await conn.execute(
                "UPDATE approval_gates SET decision=NULL "
                "WHERE tenant=%s AND request_id=%s AND gate_id='access'",
                (tenant, stop),
            )
        else:
            changes = {
                "fingerprint": "fingerprint=repeat('0',64)",
                "diff": "response=jsonb_set(response,'{diff}','[]'::jsonb)",
                "result_version": "response=jsonb_set(response,'{result,version}', "
                "to_jsonb('bad'::text))",
            }
            await conn.execute(
                f"UPDATE mockcorp_receipts SET {changes[fault]} WHERE tenant=%s AND key=%s",
                (tenant, stop_key),
            )
    response = await post(
        c,
        f"/v1/procurement/manual-reviews/{review}/resolve",
        {"expected_version": 1, "decision": "approve", "amount_cents": 4800, "reason": "checked"},
        who="finance",
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "seat_refund_stop_unproven"
    async with c["service"].connection() as conn:
        row = await (
            await conn.execute(
                "SELECT c.status,c.refund_request_id,q.state,q.stop_receipt_key "
                "FROM procurement_seat_refund_cases c "
                "JOIN procurement_seat_refund_claims q ON q.case_id=c.id WHERE c.id=%s",
                (case,),
            )
        ).fetchone()
    assert row == dict(
        status="manual_review_required",
        refund_request_id=None,
        state="reserved",
        stop_receipt_key=stop_key,
    )
    assert not c["store"].snapshot(tenant)["refunds"]


def test_historical_inactive_seat_never_qualifies_for_ordinary_refund():
    from datetime import UTC, datetime

    saved = {
        "value": {
            "id": "order",
            "purchased_at": datetime.now(UTC).isoformat(),
            "total_cents": 5500,
            "refunded_cents": 0,
        },
        "seats": {"seat": {"order_id": "order", "active": False}},
    }
    assert (
        refunds.eligibility(saved, 1)
        == "activated_proration_or_supplier_dispute_requires_manual_review"
    )
