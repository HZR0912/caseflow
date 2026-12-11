"""Conversation-bound, seat-specific refund intake and stop coordination."""

import json
import logging
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Annotated
from uuid import NAMESPACE_URL, uuid4, uuid5

from core.errors import ApprovalError
from core.graph.contracts import StrictModel
from core.memory.organization import ensure_active_member
from core.procurement import operations, refunds, seat_refund_reviews
from core.procurement import seat_aftercare as aftercare
from core.procurement.delivery import current_seat, source_seat_evidence
from core.procurement.intake import free_license_seats, license_usage
from core.procurement.manual_closure import require_open
from core.procurement.seat_capacity import refund_claims, refund_state
from core.tools.preview_auth import digest
from cryptography.fernet import InvalidToken
from pydantic import Field, model_validator

log = logging.getLogger(__name__)


class RefundSelection(StrictModel):
    request_id: str = Field(min_length=1, max_length=100)
    order_id: str = Field(min_length=1, max_length=100)
    seat_ids: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(max_length=200)
    unassigned_count: int = Field(strict=True, ge=0, le=10_000)
    reason: str = Field(min_length=1, max_length=500, pattern=r"\S")

    @model_validator(mode="after")
    def validate_selection(self):
        if len(set(self.seat_ids)) != len(self.seat_ids) or not (
            self.seat_ids or self.unassigned_count
        ):
            raise ValueError("select at least one seat without duplicate seat IDs")
        return self


class RefundSubmit(RefundSelection):
    confirmed_digest: str = Field(min_length=1, max_length=8192)


class StopSubmit(StrictModel):
    resource_version: str = Field(min_length=64, max_length=64)


async def _one(conn, query, params):
    return await (await conn.execute(query, params)).fetchone()


def _fields(body):
    return {
        **body.model_dump(include=set(RefundSelection.model_fields)),
        "seat_ids": sorted(body.seat_ids),
        "reason": body.reason.strip(),
    }


def _check_url(rid):
    return f"/v1/procurement/requests/{rid}/allocation-check"


def _unknown(reason):
    return reason in {aftercare.UNKNOWN, "procurement_allocation_batch_in_progress"} or (
        isinstance(reason, str) and ("unknown" in reason or "reconciliation" in reason)
    )


def attach_allocation_recovery(exc, request_id):
    if exc.status == 409 and _unknown(exc.detail):
        exc.assistant_allocation_check_url = _check_url(request_id)


async def _proof(conn, service, subject, source):
    if not aftercare._eligible_source(source):
        raise ApprovalError(409, "seat_aftercare_standalone_purchase_required")
    await require_open(conn, subject.tenant, source["id"])
    try:
        proof = await source_seat_evidence(conn, service, source, subject=subject)
    except (KeyError, ValueError, TypeError) as exc:
        raise ApprovalError(409, aftercare.UNPROVEN) from exc
    if proof["reason"]:
        raise ApprovalError(409, proof["reason"])
    if not proof["orders"]:
        raise ApprovalError(409, "seat_aftercare_original_payment_required")
    return proof


async def _original_stop(conn, tenant, seat_id, order_id):
    return await _one(
        conn,
        "SELECT q.asset_request_id,q.stop_receipt_key FROM procurement_seat_refund_claims q "
        "JOIN approval_requests a ON a.tenant=q.tenant AND a.id=q.asset_request_id "
        "WHERE q.tenant=%s AND q.order_id=%s AND q.seat_id=%s AND q.stop_receipt_key IS NOT NULL "
        "AND q.id::text=a.snapshot->'seat_aftercare'->>'claim_id' ORDER BY q.id DESC LIMIT 1",
        (tenant, order_id, seat_id),
    )


async def _stock(conn, service, source, proof, order, *, verify_pending=False):
    tenant, oid = source["tenant"], order["order_id"]
    saved = await (
        operations.verified_refundable_order(conn, service, tenant, oid, order["receipt_key"])
        if verify_pending
        else refunds.original(conn, tenant, oid)
    )
    if saved["key"] != order["receipt_key"]:
        raise ApprovalError(409, aftercare.UNPROVEN)
    state = refund_state(saved["value"])
    usage = (await license_usage(conn, tenant, [oid])).get(oid)
    if usage is None or usage["reserved"] or usage["reserved_people"]:
        raise ApprovalError(409, aftercare.UNKNOWN)
    claims = (await refund_claims(conn, tenant, [oid]))[oid]
    versions = {}
    for delivery in proof["deliveries"]:
        if delivery["order_id"] == oid and delivery["item_id"] == order["item_id"]:
            status = await current_seat(conn, source, delivery)
            if status["resource_version"]:
                versions[delivery["seat_id"]] = (delivery, status)
    return saved, state, claims, versions, free_license_seats(saved["value"]["quantity"], usage)


async def _checked_selection(conn, service, source, proof, fields):
    order = next((o for o in proof["orders"] if o["order_id"] == fields["order_id"]), None)
    if not order:
        raise ApprovalError(409, "seat_aftercare_original_payment_required")
    saved, state, existing, versions, free = await _stock(
        conn, service, source, proof, order, verify_pending=True
    )
    if state.blocked:
        raise ApprovalError(
            409, "seat_refund_legacy_frozen" if state.legacy_frozen else "seat_refund_full"
        )
    unoccupied = fields["unassigned_count"]
    occupied = {c["seat_id"] for c in existing}
    selected = []
    for sid in fields["seat_ids"]:
        if sid in occupied or sid not in versions:
            raise ApprovalError(409, "seat_refund_selection_unavailable")
        delivery, current = versions[sid]
        item = dict(
            seat_id=sid,
            resource_version=current["resource_version"],
            delivery_receipt_key=delivery["receipt_key"],
        )
        if current["status"] == "inactive":
            stop = await _original_stop(conn, source["tenant"], sid, order["order_id"])
            if not stop:
                raise ApprovalError(409, "seat_refund_stop_unproven")
            await seat_refund_reviews.verify_stop(
                conn,
                dict(
                    tenant=source["tenant"],
                    source_request_id=source["id"],
                    source_plan_hash=source["plan_hash"],
                    order_id=order["order_id"],
                    payment_receipt_key=saved["key"],
                ),
                {**item, **stop},
                saved,
            )
            item.update(stop)
            # An inactive seat is no longer occupied, so its new hold consumes free stock.
            unoccupied += 1
        elif not current["person_id"]:
            raise ApprovalError(409, aftercare.UNPROVEN)
        selected.append(item)
    if unoccupied > free:
        raise ApprovalError(409, "seat_refund_capacity_changed")
    units = len(selected) + fields["unassigned_count"]
    cap = seat_refund_reviews.seat_cap(saved, units)
    if cap <= 0:
        raise ApprovalError(409, "seat_refund_amount_exceeds_cap")
    route = "b2" if refunds.eligibility(saved, 1) else "b1"
    return dict(
        source_plan_hash=source["plan_hash"],
        payment_receipt_key=saved["key"],
        route=route,
        cap_cents=cap,
        seats=selected,
        seat_units=units,
        stock_digest=digest(
            {
                "order": saved["value"],
                "free": free,
                "seats": {
                    k: v for k, v in saved["seats"].items() if v["order_id"] == order["order_id"]
                },
                "claims": [{**c, "case_id": str(c["case_id"])} for c in existing],
            }
        ),
    ), saved


def _binding(subject, sid, fields, facts):
    return dict(
        purpose="seat_refund_v1",
        tenant=subject.tenant,
        actor=subject.id,
        sid=sid,
        subject_digest=digest(subject.model_dump(mode="json")),
        input=digest(fields),
        stock=digest(facts),
    )


def _check_token(service, token, binding):
    try:
        claims = json.loads(service.cipher.fernet.decrypt(token.encode()))
        if (
            datetime.fromisoformat(claims.pop("expires_at")) <= datetime.now(UTC)
            or claims != binding
        ):
            raise ValueError("seat refund confirmation changed")
    except (InvalidToken, ValueError, KeyError, TypeError) as exc:
        raise ApprovalError(409, aftercare.STALE) from exc


async def preview(conv, subject, sid, body):
    service = conv.approvals
    async with service.connection() as conn:
        source = await aftercare._conversation_source(conn, conv, subject, sid, body.request_id)
        proof = await _proof(conn, service, subject, source)
        fields = _fields(body)
        facts, _ = await _checked_selection(conn, service, source, proof, fields)
    expires = (datetime.now(UTC) + aftercare.TTL).isoformat()
    token = service.cipher.fernet.encrypt(
        json.dumps(
            {
                **_binding(subject, sid, fields, facts),
                "expires_at": expires,
            }
        ).encode()
    ).decode()
    return dict(
        route=facts["route"],
        cap_cents=facts["cap_cents"],
        confirmed_digest=token,
        expires_at=expires,
    )


async def _lock_stock(conn, tenant):
    await conn.execute("SELECT tenant FROM mockcorp_state WHERE tenant=%s FOR UPDATE", (tenant,))


async def _owner(conn, service, source, case):
    for entry in service.approvers_provider() if service.approvers_provider else []:
        person = service.current_subject(entry["id"], case["tenant"])
        if (
            person
            and person.active
            and person.id not in {case["requester"], source["requester"]}
            and person.has_role("finance")
            and "procurement.approve_high_amount" in person.capabilities
            and (person.approval_limit_cents or 0) >= case["cap_cents"]
            and await ensure_active_member(conn, person)
            and await service._in_visibility_scope(conn, source, person)
        ):
            return person.id
    raise ApprovalError(409, "procurement_refund_manual_finance_owner_required")


async def _stops_ready(conn, case):
    unfinished = await _one(
        conn,
        "SELECT 1 FROM procurement_seat_refund_claims q "
        "LEFT JOIN approval_requests a ON a.tenant=q.tenant AND a.id=q.asset_request_id "
        "LEFT JOIN execution_runs r ON r.request_id=a.id "
        "WHERE q.case_id=%s AND q.seat_id IS NOT NULL AND (q.stop_receipt_key IS NULL "
        "OR a.status IS DISTINCT FROM 'succeeded' OR NOT EXISTS (SELECT 1 FROM "
        "jsonb_array_elements(r.journal->'steps') AS step "
        "WHERE step->>'key'=q.stop_receipt_key AND step->>'operation'='money.unbind_seat' "
        "AND step->>'status'='succeeded' "
        "AND step->'outcome_unknown' IS DISTINCT FROM 'true')) LIMIT 1",
        (case["id"],),
    )
    return unfinished is None


async def _open_review(conn, service, source, case, saved):
    if not await _stops_ready(conn, case):
        return case
    await seat_refund_reviews.verify_claims(conn, case, saved, policy="seat_refund_b2")
    owner = await _owner(conn, service, source, case)
    review = str(uuid5(NAMESPACE_URL, f"caseflow:seat-refund-review:{case['id']}"))
    await conn.execute(
        "INSERT INTO procurement_manual_reviews(id,tenant,request_id,order_id,amount_cents,"
        "requester,owner_id,reason,business_reason) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            review,
            case["tenant"],
            source["id"],
            case["order_id"],
            case["cap_cents"],
            case["requester"],
            owner,
            "seat_refund_requires_finance",
            case["reason"],
        ),
    )
    result = await _one(
        conn,
        "UPDATE procurement_seat_refund_cases SET status='manual_review_required',review_id=%s, "
        "version=version+1,updated_at=now() WHERE id=%s RETURNING *",
        (review, case["id"]),
    )
    await service.audit.append(
        conn,
        case["tenant"],
        "system:seat-refund",
        "procurement.seat_refund_review_opened",
        {"case_id": str(case["id"]), "review_id": review},
        request_id=source["id"],
    )
    return result


async def _summary(conn, case, *, visible):
    rows = await (
        await conn.execute(
            "SELECT q.seat_id,q.stop_receipt_key,a.id,a.status,r.journal FROM "
            "procurement_seat_refund_claims q "
            "LEFT JOIN approval_requests a ON a.tenant=q.tenant AND a.id=q.asset_request_id "
            "LEFT JOIN execution_runs r ON r.request_id=a.id WHERE q.case_id=%s "
            "AND q.seat_id IS NOT NULL ORDER BY q.seat_id",
            (case["id"],),
        )
    ).fetchall()

    def status(row):
        if any(s.get("outcome_unknown") for s in ((row.get("journal") or {}).get("steps") or [])):
            return "outcome_unknown"
        if row.get("stop_receipt_key") and row["status"] == "succeeded":
            return "stopped"
        return row["status"] or "pending_asset_review"

    rid = case["refund_request_id"]
    execution = (
        await _one(
            conn,
            "SELECT a.status,r.journal FROM approval_requests a LEFT JOIN execution_runs r "
            "ON r.request_id=a.id WHERE a.tenant=%s AND a.id=%s",
            (case["tenant"], rid),
        )
        if rid
        else None
    )
    refund_status = (
        ("refunded" if case["status"] == "refunded" else status(execution)) if execution else None
    )
    return dict(
        case_id=str(case["id"]),
        request_id=case["source_request_id"],
        order_id=case["order_id"],
        status=case["status"],
        version=case["version"],
        seat_units=case["seat_units"],
        cap_cents=case["cap_cents"],
        review_id=case["review_id"],
        refund_request_id=rid if rid in visible else None,
        refund_status=refund_status,
        stops=[
            dict(
                seat_id=r["seat_id"],
                request_id=r["id"] if r["id"] in visible else None,
                status=status(r),
            )
            for r in rows
        ],
    )


async def _visible_children(conn, service, subject, case):
    rows = await (
        await conn.execute(
            "SELECT a.* FROM approval_requests a WHERE a.tenant=%s AND (a.id=%s OR EXISTS ("
            "SELECT 1 FROM procurement_seat_refund_claims q WHERE q.case_id=%s "
            "AND q.tenant=a.tenant AND q.asset_request_id=a.id))",
            (case["tenant"], case["refund_request_id"], case["id"]),
        )
    ).fetchall()
    visible = set()
    for child in rows:
        try:
            await service.readable(child, subject, conn=conn)
        except ApprovalError as exc:
            if exc.status not in {403, 404, 503}:
                raise
        else:
            visible.add(child["id"])
    return visible


async def _subject_summary(conn, service, subject, case):
    return await _summary(conn, case, visible=await _visible_children(conn, service, subject, case))


async def _can_resolve(conn, service, subject, source, case, review):
    if (
        subject.id != review["owner_id"]
        or review["status"] != "manual_review_required"
        or case["status"] != "manual_review_required"
        or case["refund_request_id"]
        or case["source_plan_hash"] != source["plan_hash"]
        or case["order_id"] != review["order_id"]
        or case["requester"] != review["requester"]
    ):
        return False
    try:
        await require_open(conn, subject.tenant, source["id"])
        await seat_refund_reviews.authorize(conn, service, subject, source, review, 0)
        if not await _stops_ready(conn, case):
            return False
        saved = await operations.verified_refundable_order(
            conn, service, subject.tenant, case["order_id"], case["payment_receipt_key"]
        )
        await seat_refund_reviews.verify_claims(conn, case, saved, policy="seat_refund_b2")
    except ApprovalError as exc:
        if exc.status not in {403, 404, 409, 503}:
            raise
        return False
    return True


async def _can_handle_stop(conn, service, subject, case_id, seat_id):
    if not subject.has_role("finance", "admin"):
        return False
    try:
        _, _, _, selection = await _read_stop(conn, service, subject, case_id, seat_id)
    except ApprovalError as exc:
        if exc.status not in {403, 404, 409, 503}:
            raise
        return False
    return selection is not None


async def actionable_todos(conn, service, subject, sources):
    """Batch prefilter; the same predicates as detail decide actual actionability."""
    if not sources or not subject.has_role("finance", "admin"):
        return {}
    ids = list(sources)
    stops = await (
        await conn.execute(
            "SELECT c.id, c.source_request_id, q.seat_id "
            "FROM procurement_seat_refund_cases c JOIN procurement_seat_refund_claims q "
            "ON q.case_id=c.id AND q.tenant=c.tenant "
            "WHERE c.tenant=%s AND c.source_request_id=ANY(%s) "
            "AND c.status='pending_stop' AND c.requester<>%s "
            "AND q.seat_id IS NOT NULL AND q.asset_request_id IS NULL "
            "AND q.stop_receipt_key IS NULL AND q.state='reserved'",
            (subject.tenant, ids, subject.id),
        )
    ).fetchall()
    cases = await (
        await conn.execute(
            "SELECT c.* FROM procurement_seat_refund_cases c "
            "JOIN procurement_manual_reviews r ON r.tenant=c.tenant "
            "AND r.request_id=c.source_request_id AND r.id=c.review_id "
            "WHERE c.tenant=%s AND c.source_request_id=ANY(%s) "
            "AND c.status='manual_review_required' AND c.refund_request_id IS NULL "
            "AND r.status='manual_review_required' AND r.owner_id=%s",
            (subject.tenant, ids, subject.id),
        )
    ).fetchall()
    counts = {}

    def add(rid, key):
        counts.setdefault(rid, dict(pending_stops=0, pending_reviews=0))[key] += 1

    for stop in stops:
        if await _can_handle_stop(conn, service, subject, stop["id"], stop["seat_id"]):
            add(stop["source_request_id"], "pending_stops")
    for case in cases:
        rid = case["source_request_id"]
        review = await _one(
            conn,
            "SELECT * FROM procurement_manual_reviews WHERE tenant=%s AND request_id=%s AND id=%s",
            (subject.tenant, rid, case["review_id"]),
        )
        if review and await _can_resolve(conn, service, subject, sources[rid], case, review):
            add(rid, "pending_reviews")
    return counts


async def request_projection(service, subject, rid):
    async with service.connection() as conn:
        await aftercare._subject(conn, service, subject)
        source = await aftercare._source(conn, service, subject, rid)
        cases = await (
            await conn.execute(
                "SELECT * FROM procurement_seat_refund_cases "
                "WHERE tenant=%s AND source_request_id=%s ORDER BY created_at DESC,id DESC",
                (subject.tenant, rid),
            )
        ).fetchall()
        projections, reviews = [], []
        for case in cases:
            view = await _subject_summary(conn, service, subject, case)
            for stop in view["stops"]:
                stop["can_handle_stop"] = stop[
                    "status"
                ] == "pending_asset_review" and await _can_handle_stop(
                    conn, service, subject, case["id"], stop["seat_id"]
                )
                if stop["can_handle_stop"]:
                    stop["handle_url"] = (
                        f"/v1/assistant/seat-refund-cases/{case['id']}/stops/{stop['seat_id']}"
                    )
            projections.append(view)
            if not case["review_id"]:
                continue
            review = await _one(
                conn,
                "SELECT * FROM procurement_manual_reviews "
                "WHERE tenant=%s AND request_id=%s AND id=%s",
                (subject.tenant, rid, case["review_id"]),
            )
            if review:
                reviews.append(
                    dict(
                        **seat_refund_reviews.result(review),
                        case_id=view["case_id"],
                        cap_cents=case["cap_cents"],
                        refund_status=view["refund_status"],
                        can_resolve=await _can_resolve(
                            conn, service, subject, source, case, review
                        ),
                        decision_actor=review["decision_actor"],
                        decision_at=review["decision_at"],
                        decision_reason=review["decision_reason"],
                    )
                )
                reviews[-1]["execution_request_id"] = view["refund_request_id"]
    return dict(cases=projections, reviews=reviews)


async def submit(conv, subject, sid, key, body):
    service = conv.approvals
    fields = _fields(body)
    input_hash = digest(dict(sid=sid, fields=fields, confirmation=body.confirmed_digest))
    async with service.session() as (conn, _):
        source = await aftercare._conversation_source(conn, conv, subject, sid, body.request_id)
        async with conn.transaction():
            case = await _submit_case(
                conn, service, subject, sid, key, body, source, fields, input_hash
            )
        return await _subject_summary(conn, service, subject, case)


async def _submit_case(conn, service, subject, sid, key, body, source, fields, input_hash):
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
        (f"seat-refund:{subject.tenant}:{subject.id}:{key}",),
    )
    existing = await _one(
        conn,
        "SELECT * FROM procurement_seat_refund_cases "
        "WHERE tenant=%s AND requester=%s AND business_key=%s",
        (subject.tenant, subject.id, key),
    )
    if existing:
        if existing["input_hash"] != input_hash or existing["source_request_id"] != source["id"]:
            raise ApprovalError(409, "seat_refund_key_conflict")
        return existing
    proof = await _proof(conn, service, subject, source)
    await _lock_stock(conn, subject.tenant)
    parent = await _one(
        conn,
        "SELECT * FROM approval_requests WHERE tenant=%s AND id=%s FOR UPDATE",
        (subject.tenant, source["id"]),
    )
    if (
        not parent
        or parent["plan_hash"] != source["plan_hash"]
        or parent["snapshot"] != source["snapshot"]
    ):
        raise ApprovalError(409, aftercare.STALE)
    await aftercare._subject(conn, service, subject)
    await require_open(conn, subject.tenant, parent["id"])
    facts, saved = await _checked_selection(conn, service, parent, proof, fields)
    _check_token(service, body.confirmed_digest, _binding(subject, sid, fields, facts))
    case = await _one(
        conn,
        "INSERT INTO procurement_seat_refund_cases(id,tenant,source_request_id,order_id,"
        "requester,business_key,input_hash,reason,payment_receipt_key,source_plan_hash,"
        "seat_units,cap_cents,status) "
        "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
        (
            uuid4(),
            subject.tenant,
            source["id"],
            body.order_id,
            subject.id,
            key,
            input_hash,
            fields["reason"],
            facts["payment_receipt_key"],
            facts["source_plan_hash"],
            facts["seat_units"],
            facts["cap_cents"],
            "awaiting_approval" if facts["route"] == "b1" else "pending_stop",
        ),
    )
    for seat in facts["seats"]:
        await conn.execute(
            "INSERT INTO procurement_seat_refund_claims"
            "(case_id,tenant,order_id,seat_id,units,"
            "asset_request_id,stop_receipt_key) VALUES(%s,%s,%s,%s,1,%s,%s)",
            (
                case["id"],
                subject.tenant,
                body.order_id,
                seat["seat_id"],
                seat.get("asset_request_id"),
                seat.get("stop_receipt_key"),
            ),
        )
    if body.unassigned_count:
        await conn.execute(
            "INSERT INTO procurement_seat_refund_claims(case_id,tenant,order_id,"
            "units) VALUES(%s,%s,%s,%s)",
            (case["id"], subject.tenant, body.order_id, body.unassigned_count),
        )
    if facts["route"] == "b1":
        claims = await seat_refund_reviews.verify_claims(conn, case, saved, policy="seat_refund_b1")
        request, prepared = await seat_refund_reviews.prepare_case(
            conn, parent, case, saved, claims, amount=case["cap_cents"]
        )
        rid = str(uuid5(NAMESPACE_URL, f"caseflow:seat-refund:{case['id']}"))
        await service.persist_prepared(
            conn,
            request,
            subject,
            "p7o:" + case["id"].hex,
            prepared,
            rid,
            input_hash,
        )
        await operations.link(conn, parent, rid, "refund", subject)
        await conn.execute(
            "UPDATE procurement_seat_refund_cases SET refund_request_id=%s WHERE id=%s",
            (rid, case["id"]),
        )
        case["refund_request_id"] = rid
    else:
        case = await _open_review(conn, service, parent, case, saved)
    await service.audit.append(
        conn,
        subject.tenant,
        "user:" + subject.id,
        "procurement.seat_refund_submitted",
        {
            "case_id": str(case["id"]),
            "route": facts["route"],
            "seat_units": case["seat_units"],
        },
        request_id=parent["id"],
    )
    return case


async def discover(conn, service, subject, source, result):
    rid = source["id"]
    cases = await (
        await conn.execute(
            "SELECT * FROM procurement_seat_refund_cases "
            "WHERE tenant=%s AND source_request_id=%s AND requester=%s "
            "ORDER BY created_at DESC,id DESC LIMIT 50",
            (subject.tenant, rid, subject.id),
        )
    ).fetchall()
    result["cases"] = [await _subject_summary(conn, service, subject, row) for row in cases]
    try:
        proof = await _proof(conn, service, subject, source)
    except ApprovalError as exc:
        if exc.status != 409:
            raise
        result.update(status="blocked", reason=exc.detail)
        if _unknown(exc.detail):
            result.update(outcome_unknown=True, allocation_check_url=_check_url(rid))
        return result
    for order in proof["orders"]:
        oid = order["order_id"]
        group = dict(
            order_id=oid,
            item_id=order["item_id"],
            seats=[],
            unassigned_count=0,
            refunded_count=0,
            refunded_seat_ids=[],
            reference_unit_cap_cents=None,
        )
        result["orders"].append(group)
        try:
            saved, state, claims, versions, free = await _stock(conn, service, source, proof, order)
            group.update(
                refunded_count=state.refunded_count, refunded_seat_ids=sorted(state.refunded_ids)
            )
            if state.blocked:
                group["blocked_reason"] = (
                    "seat_refund_legacy_frozen" if state.legacy_frozen else "seat_refund_full"
                )
            else:
                group.update(
                    unassigned_count=free,
                    reference_unit_cap_cents=seat_refund_reviews.seat_cap(saved, 1),
                )
            reserved = {c["seat_id"] for c in claims}
            people = await aftercare._people(
                conn, subject, source["snapshot"]["procurement"]["department_id"]
            )
            for seat_id, (_, current) in sorted(versions.items()):
                holder = current["person_id"]
                group["seats"].append(
                    dict(
                        seat_id=seat_id,
                        status="refunded"
                        if seat_id in state.refunded_ids
                        else "inactive"
                        if current["status"] == "inactive"
                        else "active",
                        holder_person_id=holder if holder in people else None,
                        resource_version=current["resource_version"],
                        selectable=not state.blocked
                        and seat_id not in reserved
                        and (
                            current["status"] != "inactive"
                            or bool(await _original_stop(conn, subject.tenant, seat_id, oid))
                        ),
                    )
                )
        except ApprovalError as exc:
            if exc.status != 409:
                raise
            group.update(blocked_reason=exc.detail, unassigned_count=0)
            if _unknown(exc.detail):
                result.update(outcome_unknown=True, allocation_check_url=_check_url(rid))
    result["status"] = (
        "ready" if any(not o.get("blocked_reason") for o in result["orders"]) else "blocked"
    )
    return result


async def _case_row(conn, tenant, case_id, *, lock=False):
    row = await _one(
        conn,
        "SELECT * FROM procurement_seat_refund_cases WHERE tenant=%s AND id=%s"
        + (" FOR UPDATE" if lock else ""),
        (tenant, case_id),
    )
    if row is None:
        raise ApprovalError(404, "seat_refund_case_not_found")
    return row


async def advance_stops(service, tenant, case_id, *, connection=None):
    """Idempotent post-commit callback: open exactly one review after every stop is proven."""
    context = nullcontext(connection) if connection is not None else service.connection()
    async with context as conn, conn.transaction():
        return await _advance_locked(conn, service, tenant, case_id)


async def _advance_locked(conn, service, tenant, case_id):
    await _lock_stock(conn, tenant)
    case = await _case_row(conn, tenant, case_id)
    if case["status"] != "pending_stop":
        return case
    source = await _one(
        conn,
        "SELECT * FROM approval_requests WHERE tenant=%s AND id=%s FOR UPDATE",
        (tenant, case["source_request_id"]),
    )
    case = await _case_row(conn, tenant, case_id, lock=True)
    if case["status"] != "pending_stop":
        return case
    if not source or source["plan_hash"] != case["source_plan_hash"]:
        raise ApprovalError(409, aftercare.UNPROVEN)
    await require_open(conn, tenant, source["id"])
    if not await _stops_ready(conn, case):
        return case
    saved = await operations.verified_refundable_order(
        conn,
        service,
        tenant,
        case["order_id"],
        case["payment_receipt_key"],
    )
    return await _open_review(conn, service, source, case, saved)


async def project_stop_execution(service, conn, row):
    stop = row["snapshot"].get("seat_aftercare") or {}
    if stop.get("kind") != "refund_stop":
        return
    try:
        await advance_stops(service, row["tenant"], stop["case_id"], connection=conn)
    except ApprovalError as exc:
        # Follow-up cannot rewrite the completed asset job; explicit refresh can retry it.
        if exc.status not in {403, 404, 409}:
            raise
        log.warning("seat_refund_stop_review_deferred status=%d", exc.status)


async def refresh_case(conv, subject, sid, case_id):
    service = conv.approvals
    async with service.connection() as conn:
        case = await _case_row(conn, subject.tenant, case_id)
        await aftercare._conversation_source(conn, conv, subject, sid, case["source_request_id"])
        if subject.id != case["requester"]:
            raise ApprovalError(404, "seat_refund_case_not_found")
    case = await advance_stops(service, subject.tenant, case_id)
    async with service.connection() as conn:
        return await _subject_summary(conn, service, subject, case)


async def _read_stop(conn, service, subject, case_id, seat_id):
    await aftercare._subject(conn, service, subject)
    case = await _case_row(conn, subject.tenant, case_id)
    source = await aftercare._source(conn, service, subject, case["source_request_id"])
    claim = await _one(
        conn,
        "SELECT * FROM procurement_seat_refund_claims "
        "WHERE case_id=%s AND seat_id=%s AND state='reserved'",
        (case_id, seat_id),
    )
    if not claim:
        raise ApprovalError(404, "seat_refund_stop_not_found")
    if claim["asset_request_id"]:
        asset = await aftercare._source(conn, service, subject, claim["asset_request_id"])
        return case, claim, asset, None
    if case["status"] != "pending_stop" or claim["stop_receipt_key"]:
        raise ApprovalError(409, "seat_refund_stop_not_pending")
    if "finance.preview_balance" not in subject.capabilities:
        raise ApprovalError(403, aftercare.DENIED)
    if case["source_plan_hash"] != source["plan_hash"]:
        raise ApprovalError(409, aftercare.UNPROVEN)
    unknown = await _one(
        conn,
        "SELECT 1 FROM procurement_seat_refund_claims q JOIN execution_runs r "
        "ON q.asset_request_id=r.request_id WHERE q.case_id=%s AND q.tenant=%s "
        "AND EXISTS (SELECT 1 FROM jsonb_array_elements(r.journal->'steps') step "
        "WHERE step->'outcome_unknown'='true') LIMIT 1",
        (case_id, subject.tenant),
    )
    if unknown:
        raise ApprovalError(409, aftercare.UNKNOWN)
    requester = service.current_subject(case["requester"], subject.tenant)
    if requester is None or not requester.active:
        raise ApprovalError(403, aftercare.DENIED)
    proof = await _proof(conn, service, requester, source)
    delivery = next(
        (
            d
            for d in proof["deliveries"]
            if d["seat_id"] == seat_id and d["order_id"] == case["order_id"]
        ),
        None,
    )
    live = await current_seat(conn, source, delivery) if delivery else None
    if not live or live["status"] != "verified" or not live["resource_version"]:
        raise ApprovalError(409, aftercare.UNPROVEN)
    if not await aftercare._authority(conn, service, subject, live["person_id"]):
        raise ApprovalError(403, aftercare.DENIED)
    await service.require(subject, "approval.create")
    selection = dict(
        request_id=source["id"],
        requester=case["requester"],
        order_id=case["order_id"],
        seat_id=seat_id,
        item_id=delivery["item_id"],
        department_id=source["snapshot"]["procurement"]["department_id"],
        holder_person_id=live["person_id"],
        reason=case["reason"],
        resource_version=live["resource_version"],
        source_plan_hash=case["source_plan_hash"],
        payment_receipt_key=case["payment_receipt_key"],
        delivery_receipt_key=delivery["receipt_key"],
        delivery_request_id=delivery["source_id"],
    )
    return case, claim, None, selection


async def read_stop(service, subject, case_id, seat_id):
    async with service.connection() as conn:
        _, _, asset, selection = await _read_stop(conn, service, subject, case_id, seat_id)
    if asset:
        return dict(seat_id=seat_id, request_id=asset["id"], status=asset["status"])
    return dict(
        seat_id=seat_id,
        request_id=None,
        status="pending_asset_review",
        holder_person_id=selection["holder_person_id"],
        resource_version=selection["resource_version"],
    )


async def submit_stop(service, inventory, subject, case_id, seat_id, body, bearer):
    from core.assets.workflow import prepare_seat_stop, submit_seat_stop

    async with service.connection() as conn:
        _, claim, asset, selection = await _read_stop(conn, service, subject, case_id, seat_id)
    if asset:
        return dict(seat_id=seat_id, request_id=asset["id"], status=asset["status"])
    if body.resource_version != selection["resource_version"]:
        raise ApprovalError(409, aftercare.STALE)
    snapshot = await aftercare._inventory(inventory, subject, selection, bearer)
    prepared = await prepare_seat_stop(
        service,
        subject,
        case_id=str(case_id),
        claim_id=claim["id"],
        snapshot_id=snapshot,
        selection=selection,
    )
    async with service.session() as (conn, _), conn.transaction():
        # Serialize duplicate staff submissions before reserving stock or linking a child.
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (f"seat-stop:{subject.tenant}:{case_id}:{claim['id']}",),
        )
        current = await _one(
            conn,
            "SELECT asset_request_id FROM procurement_seat_refund_claims WHERE id=%s AND tenant=%s",
            (claim["id"], subject.tenant),
        )
        if current and current["asset_request_id"]:
            asset = await aftercare._source(conn, service, subject, current["asset_request_id"])
        else:
            asset = await submit_seat_stop(
                service.on_connection(conn),
                subject,
                case_id=str(case_id),
                claim_id=claim["id"],
                prepared=prepared,
            )
    return dict(seat_id=seat_id, request_id=asset["id"], status=asset["status"])
