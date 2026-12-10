"""Resolve a seat-specific manual review; no supplier write occurs in this transaction."""

from datetime import UTC, datetime
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from core.errors import ApprovalError
from core.graph.contracts import StrictModel
from core.memory.organization import ensure_active_member
from core.procurement import refunds
from core.procurement.seat_capacity import free_seats, refund_capacity, refund_claims
from core.tools.payload import PreparedApproval
from pydantic import Field, model_validator


class ResolveReview(StrictModel):
    expected_version: int = Field(strict=True, ge=1)
    decision: Literal["approve", "reject"]
    amount_cents: int | None = Field(default=None, strict=True, gt=0)
    reason: str = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def check_decision(self):
        if not self.reason.strip() or (self.decision == "approve") != (
            self.amount_cents is not None
        ):
            raise ValueError("decision requires amount only for approval and a reason")
        return self


async def _one(conn, sql, params):
    return await (await conn.execute(sql, params)).fetchone()


async def claims_for(conn, case):
    return await (
        await conn.execute(
            "SELECT * FROM procurement_seat_refund_claims WHERE case_id=%s "
            "ORDER BY seat_id NULLS LAST",
            (case["id"],),
        )
    ).fetchall()


async def verify_stop(conn, case, claim, saved):
    from core.procurement.receipt_evidence import aftercare_after

    seat_id = claim["seat_id"]
    seat = saved["seats"].get(seat_id)
    effect = await _one(
        conn,
        "SELECT e.*,r.status_code,r.fingerprint,r.response,v.version AS current_revision, "
        "a.snapshot,a.plan_hash,a.requester,g.decision,g.contract, "
        "q.id AS claim_id,q.seat_id,c.id::text AS case_id,c.source_request_id, "
        "c.order_id,c.requester AS buyer "
        "FROM mockcorp_asset_effects e "
        "JOIN mockcorp_receipts r ON r.tenant=e.tenant AND r.key=e.receipt_key "
        "JOIN mockcorp_resource_versions v ON v.tenant=e.tenant AND v.collection='seats' "
        "AND v.resource_id=%s "
        "JOIN approval_requests a ON a.tenant=e.tenant AND a.id=e.request_id "
        "JOIN approval_gates g ON g.tenant=a.tenant AND g.request_id=a.id AND g.gate_id='access' "
        "JOIN procurement_seat_refund_claims q ON q.tenant=e.tenant "
        "AND q.asset_request_id=e.request_id AND q.stop_receipt_key=e.receipt_key "
        "AND q.id::text=a.snapshot->'seat_aftercare'->>'claim_id' "
        "JOIN procurement_seat_refund_cases c ON c.id=q.case_id AND c.tenant=q.tenant "
        "AND c.order_id=q.order_id "
        "WHERE e.tenant=%s AND e.request_id=%s AND e.receipt_key=%s "
        "AND e.resource_id=%s AND e.operation='money.unbind_seat'",
        (
            seat_id,
            case["tenant"],
            claim["asset_request_id"],
            claim["stop_receipt_key"],
            f"user_binding:{seat_id}",
        ),
    )
    bad = ApprovalError(409, "seat_refund_stop_unproven")
    if not effect or not seat or seat.get("active") is not False:
        raise bad
    changes = effect["changes"]
    selection = (effect["snapshot"].get("seat_aftercare") or {}).get("selection") or {}
    bind_key = selection.get("delivery_receipt_key")
    if (
        not isinstance(changes, list)
        or len(changes) != 1
        or not isinstance(changes[0], dict)
        or not isinstance(before := changes[0].get("before"), dict)
        or before.get("id") != seat_id
        or before.get("order_id") != case["order_id"]
        or before.get("item") != saved["value"]["item"]
        or effect["seat_id"] != seat_id
        or effect["source_request_id"] != case["source_request_id"]
        or effect["order_id"] != case["order_id"]
        or not bind_key
        or selection.get("source_plan_hash") != case["source_plan_hash"]
        or selection.get("payment_receipt_key") != case["payment_receipt_key"]
        or effect["current_revision"] < 2
    ):
        raise bad
    try:
        after, revision = aftercare_after(effect, before, effect["current_revision"] - 1, bind_key)
    except ApprovalError as exc:
        raise bad from exc
    if after != seat or revision != effect["current_revision"]:
        raise bad


def seat_cap(saved, units):
    order = saved["value"]
    receipt = saved["response"]["result"]
    quantity, total = order["quantity"], order["total_cents"]
    if type(quantity) is not int or quantity <= 0 or type(total) is not int or total <= 0:
        raise ApprovalError(409, "seat_refund_unit_price_unproven")
    unit = receipt.get("unit_price_cents")
    if (
        receipt.get("quantity") != quantity
        or receipt.get("total_cents") != total
        or type(unit) is not int
        or unit <= 0
        or unit * quantity != total
    ):
        raise ApprovalError(409, "seat_refund_unit_price_unproven")
    return min(unit * units, total - order["refunded_cents"])


async def verify_claims(conn, case, saved, *, policy):
    claims = await claims_for(conn, case)
    if not claims or any(c["state"] != "reserved" for c in claims):
        raise ApprovalError(409, "seat_refund_claim_changed")
    if sum(c["units"] for c in claims) != case["seat_units"]:
        raise ApprovalError(409, "seat_refund_claim_changed")
    order = saved["value"]
    active = {k for k, s in saved["seats"].items() if s["order_id"] == order["id"] and s["active"]}
    all_claims = (await refund_claims(conn, case["tenant"], [case["order_id"]]))[case["order_id"]]
    state, pending = refund_capacity(order, active, all_claims)
    if state.blocked:
        raise ApprovalError(409, "seat_refund_capacity_changed")
    free_seats(
        order["quantity"],
        refunded_count=state.refunded_count,
        occupied=len(active),
        reserved=0,
        pending_refund=pending,
    )
    if policy == "seat_refund_b1":
        if any(c["seat_id"] for c in claims) or refunds.eligibility(saved, 1):
            raise ApprovalError(409, "seat_refund_b1_ineligible")
    else:
        for c in claims:
            if c["seat_id"] is not None:
                await verify_stop(conn, case, c, saved)
    return claims


def frozen_proof(case, claims, review, amount):
    return {
        "case_id": str(case["id"]),
        "source_request_id": case["source_request_id"],
        "source_plan_hash": case["source_plan_hash"],
        "order_id": case["order_id"],
        "payment_receipt_key": case["payment_receipt_key"],
        "seat_units": case["seat_units"],
        "cap_cents": case["cap_cents"],
        "amount_cents": amount,
        "unassigned_count": sum(c["units"] for c in claims if c["seat_id"] is None),
        "seats": [
            {k: c[k] for k in ("seat_id", "asset_request_id", "stop_receipt_key")}
            for c in claims
            if c["seat_id"] is not None
        ],
        "review_id": review["id"] if review else None,
        "decision_actor": review["decision_actor"] if review else None,
        "decision_at": review["decision_at"].astimezone(UTC).isoformat() if review else None,
        "decision_reason": review["decision_reason"] if review else None,
        "review_version": review["version"] if review else None,
    }


async def prepare_case(conn, parent, case, saved, claims, *, amount, review=None):
    policy = "seat_refund_b2" if review else "seat_refund_b1"
    body = refunds.RefundRequest(
        order_id=case["order_id"], amount_cents=amount, reason=case["reason"]
    )
    proof = frozen_proof(case, claims, review, amount)
    snapshot, plan = await refunds.prepare(
        conn,
        case["tenant"],
        case["requester"],
        parent["snapshot"]["procurement"]["department_id"],
        body,
        saved,
        seat_proof=proof,
        policy=policy,
    )
    return body, PreparedApproval(snapshot, plan)


async def verify_execution(conn, row, saved):
    from core.graph.approval_service import digest

    refund = row["snapshot"]["procurement"]["refund"]
    proof = refund.get("proof") or {}
    bad = ApprovalError(409, "seat_refund_frozen_proof_mismatch")
    try:
        case_id = UUID(proof["case_id"])
    except (ValueError, KeyError, TypeError) as exc:
        raise bad from exc
    case = await _one(
        conn,
        "SELECT * FROM procurement_seat_refund_cases WHERE tenant=%s AND id=%s",
        (row["tenant"], case_id),
    )
    if (
        not case
        or case["refund_request_id"] != row["id"]
        or case["requester"] != row["requester"]
        or case["payment_receipt_key"] != saved["key"]
        or case["order_id"] != refund["order_id"]
        or refund.get("proof_digest") != digest(proof)
    ):
        raise bad
    parent = await _one(
        conn,
        "SELECT * FROM approval_requests WHERE tenant=%s AND id=%s",
        (row["tenant"], case["source_request_id"]),
    )
    if not parent or parent["plan_hash"] != case["source_plan_hash"]:
        raise bad
    review = None
    if refund["policy"] == "seat_refund_b2":
        review = await _one(
            conn,
            "SELECT * FROM procurement_manual_reviews WHERE tenant=%s AND id=%s",
            (row["tenant"], case["review_id"]),
        )
        if (
            not review
            or review["status"] != "approved"
            or review["execution_request_id"] != row["id"]
            or review["approved_cents"] != refund["amount_cents"]
            or review["decision_actor"] in {None, case["requester"], parent["requester"]}
            or not review["decision_at"]
        ):
            raise bad
    elif case["review_id"]:
        raise bad
    if case["status"] == "refunded":
        # Lost response: only the exact successful supplier receipt permits retry.
        from core.graph.contracts import Plan
        from core.tools.execution import idempotency_key

        step = Plan.model_validate(row["snapshot"]["plan"]).steps[0]
        key = idempotency_key(row["tenant"], row["id"], row["plan_hash"], step, step.arguments)
        receipt = await _one(
            conn,
            "SELECT response FROM mockcorp_receipts WHERE tenant=%s AND key=%s AND status_code=201",
            (row["tenant"], key),
        )
        result = (receipt or {}).get("response", {}).get("result", {})
        claims = await claims_for(conn, case)
        if (
            result.get("order_id") != case["order_id"]
            or result.get("amount_cents") != refund["amount_cents"]
            or not claims
            or any(c["state"] != "refunded" for c in claims)
        ):
            raise bad
    elif case["status"] == "awaiting_approval":
        claims = await verify_claims(conn, case, saved, policy=refund["policy"])
        if (
            not 0
            < refund["amount_cents"]
            <= min(case["cap_cents"], seat_cap(saved, case["seat_units"]))
        ):
            raise bad
    else:
        raise bad
    if proof != frozen_proof(case, claims, review, refund["amount_cents"]):
        raise bad


async def authorize(conn, service, subject, parent, review, amount):
    from core.policy.opa_client import PolicyContext, PolicyQuery, PolicyResource
    from core.procurement.allocation_verification import live_subject

    live = await live_subject(conn, service, subject)
    if (
        live.id != review["owner_id"]
        or live.id in {review["requester"], parent["requester"]}
        or not live.has_role("finance")
        or "procurement.approve_high_amount" not in live.capabilities
        or (live.approval_limit_cents or 0) < amount
    ):
        raise ApprovalError(403, "seat_refund_independent_finance_required")
    try:
        await service.readable(parent, live, conn=conn)
    except ApprovalError as exc:
        if exc.status == 403:
            raise ApprovalError(404, "manual_review_not_found") from exc
        raise
    decision = await service.policy.authorize(
        PolicyQuery(
            subject=live,
            action="procurement.manual_review.resolve",
            resource=PolicyResource(type="approval_request", id=review["id"]),
            context=PolicyContext(
                requester_id=review["requester"],
                target_id=review["owner_id"],
                amount_cents=amount,
                prior_approvers=[parent["requester"]],
                business_type="procurement",
            ),
        )
    )
    if decision.degraded:
        raise ApprovalError(503, "manual_review_policy_unavailable")
    if not decision.allow:
        raise ApprovalError(403, decision.reason)
    return live


def source_policy_input(row):
    return tuple(row[k] for k in ("id", "requester", "plan_hash", "snapshot", "workflow_version"))


def result(review):
    return {
        "review_id": review["id"],
        "status": review["status"],
        "version": review["version"],
        "approved_cents": review["approved_cents"],
        "execution_request_id": review["execution_request_id"],
    }


async def resolve(service, subject, review_id, key: UUID, body: ResolveReview):
    from core.graph.approval_service import digest

    input_hash = digest(body.model_dump(mode="json"))
    for _ in range(3):
        resolved = await _resolve_attempt(service, subject, review_id, key, body, input_hash)
        if resolved is not None:
            return resolved
    raise ApprovalError(409, "manual_review_state_changed")


async def _resolve_attempt(service, subject, review_id, key, body, input_hash):
    from core.procurement import operations
    from core.procurement.allocation_verification import live_subject

    async with service.connection() as conn:
        authorized_review = await _one(
            conn,
            "SELECT * FROM procurement_manual_reviews WHERE tenant=%s AND id=%s",
            (subject.tenant, review_id),
        )
        if not authorized_review:
            raise ApprovalError(404, "manual_review_not_found")
        authorized_source = await service.row(conn, authorized_review["request_id"], subject)
        authorized_subject = await authorize(
            conn,
            service,
            subject,
            authorized_source,
            authorized_review,
            body.amount_cents or authorized_review["approved_cents"] or 0,
        )
    async with service.connection() as conn, conn.transaction():
        await conn.execute(
            "SELECT tenant FROM mockcorp_state WHERE tenant=%s FOR UPDATE", (subject.tenant,)
        )
        parent = await _one(
            conn,
            "SELECT * FROM approval_requests WHERE tenant=%s AND id=%s FOR UPDATE",
            (subject.tenant, authorized_source["id"]),
        )
        case = await _one(
            conn,
            "SELECT * FROM procurement_seat_refund_cases WHERE tenant=%s AND review_id=%s "
            "FOR UPDATE",
            (subject.tenant, review_id),
        )
        review = await _one(
            conn,
            "SELECT * FROM procurement_manual_reviews WHERE tenant=%s AND id=%s FOR UPDATE",
            (subject.tenant, review_id),
        )
        if (
            review != authorized_review
            or parent is None
            or source_policy_input(parent) != source_policy_input(authorized_source)
        ):
            return None  # Release the locks before reauthorizing changed inputs.
        live = await live_subject(conn, service, subject)
        if live != authorized_subject:
            return None
        if not await service._in_visibility_scope(conn, parent, live):
            raise ApprovalError(404, "manual_review_not_found")
        if review["resolve_key"] == key:
            if review["resolve_hash"] != input_hash or review["decision_actor"] != subject.id:
                raise ApprovalError(409, "manual_review_key_conflict")
            return result(review)
        if (
            not case
            or case["status"] != "manual_review_required"
            or review["status"] != "manual_review_required"
            or review["version"] != body.expected_version
            or case["source_request_id"] != parent["id"]
            or case["source_plan_hash"] != parent["plan_hash"]
            or case["order_id"] != review["order_id"]
            or case["requester"] != review["requester"]
            or case["refund_request_id"]
        ):
            raise ApprovalError(409, "manual_review_state_changed")
        now = datetime.now(UTC)
        rid = None
        new = {
            **review,
            "status": "approved" if body.decision == "approve" else "rejected",
            "version": review["version"] + 1,
            "decision_actor": subject.id,
            "decision_at": now,
            "decision_reason": body.reason,
            "approved_cents": body.amount_cents,
        }
        if body.decision == "approve":
            saved = await operations.verified_refundable_order(
                conn, service, subject.tenant, case["order_id"], case["payment_receipt_key"]
            )
            claims = await verify_claims(conn, case, saved, policy="seat_refund_b2")
            if body.amount_cents > min(
                case["cap_cents"], review["amount_cents"], seat_cap(saved, case["seat_units"])
            ):
                raise ApprovalError(409, "seat_refund_amount_exceeds_cap")
            requester = service.current_subject(case["requester"], subject.tenant)
            if (
                not requester
                or not requester.active
                or not await ensure_active_member(conn, requester)
            ):
                raise ApprovalError(403, "seat_refund_requester_inactive")
            rid = str(uuid5(NAMESPACE_URL, "caseflow:seat-refund:" + str(case["id"])))
            request, prepared = await prepare_case(
                conn, parent, case, saved, claims, amount=body.amount_cents, review=new
            )
            await service.persist_prepared(
                conn,
                request,
                requester,
                "p7o:" + case["id"].hex,
                prepared,
                rid,
                input_hash,
            )
            await operations.link(conn, parent, rid, "refund", subject)
        else:
            await conn.execute(
                "UPDATE procurement_seat_refund_claims SET state='released' "
                "WHERE case_id=%s AND state='reserved'",
                (case["id"],),
            )
        await conn.execute(
            "UPDATE procurement_manual_reviews SET status=%s,version=%s,decision_actor=%s,"
            "decision_at=%s,decision_reason=%s,approved_cents=%s,resolve_key=%s,resolve_hash=%s,"
            "execution_request_id=%s WHERE id=%s",
            (
                new["status"],
                new["version"],
                subject.id,
                now,
                body.reason,
                body.amount_cents,
                key,
                input_hash,
                rid,
                review_id,
            ),
        )
        await conn.execute(
            "UPDATE procurement_seat_refund_cases SET status=%s,version=version+1,"
            "refund_request_id=%s,updated_at=now() WHERE id=%s",
            ("awaiting_approval" if rid else "rejected", rid, case["id"]),
        )
        await service.audit.append(
            conn,
            subject.tenant,
            "user:" + subject.id,
            "procurement.manual_review_resolved",
            {
                "review_id": review_id,
                "case_id": str(case["id"]),
                "decision": body.decision,
                "amount_cents": body.amount_cents,
                "reason": body.reason,
                "execution_request_id": rid,
            },
            request_id=parent["id"],
        )
        return result({**new, "execution_request_id": rid})
