from __future__ import annotations

import hashlib
import json
import time

from core.tools.compensation import compensation_key

from apps.mockcorp.compensation import compensate
from apps.mockcorp.domain import BusinessError, apply
from apps.mockcorp.models import MockSettings
from apps.mockcorp.store import (
    LogEntry,
    Outcome,
    PostgresStore,
    Reply,
    Store,
    locked_refund_capacity,
)

COMMON_FAULTS = {"500", "429", "timeout", "slow", "timeout_after_commit"}
BUSINESS_FAULTS = {
    "duplicate_name": ({"identity.create_user"}, 409),
    "domain_policy": ({"identity.create_mailbox"}, 403),
    "seat_limit": ({"code.invite_member"}, 409),
    "invite_rate_limit": ({"code.invite_member"}, 429),
    "insufficient_funds": ({"money.create_order"}, 409),
    "approval_timeout": ({"money.create_order", "money.bind_seat", "money.refund"}, 504),
    "partial_success": ({"ticket.assign_tickets"}, 207),
}


def error_reply(status: int, code: str, *, retryable: bool = False) -> Reply:
    return Reply(
        status,
        {"error": {"code": code, "retryable": retryable}},
        {"Retry-After": "1"} if status == 429 else {},
    )


def _result_id(result) -> str | None:
    """从业务返回值里取资源 ID，只用于日志定位，不参与业务逻辑。

    两种形状：业务函数的原始返回值（`{"id": ...}`），以及幂等收据里存的完整响应体
    （`{"result": {"id": ...}, "diff": [...]}`）。
    """
    if isinstance(result, dict):
        if isinstance(result.get("id"), str):
            return result["id"]
        return _result_id(result.get("result"))
    return None


def _seat_refund(cursor, state, tenant, payload, key):
    from datetime import UTC, datetime, timedelta

    from core.graph.contracts import PlanStep
    from core.tools.execution import idempotency_key
    from core.tools.preview_auth import digest

    case_id, order_id = payload["case_id"], payload["order_id"]
    case = cursor.execute(
        "SELECT * FROM procurement_seat_refund_cases WHERE tenant=%s AND id=%s FOR UPDATE",
        (tenant, case_id),
    ).fetchone()
    if (
        not case
        or case["order_id"] != order_id
        or case["status"] != "awaiting_approval"
        or case["review_id"] != payload.get("review_id")
        or not case["refund_request_id"]
    ):
        raise BusinessError(409, "seat_refund_case_changed")
    execution = cursor.execute(
        "SELECT a.*,r.journal FROM approval_requests a JOIN execution_runs r ON r.request_id=a.id "
        "WHERE a.tenant=%s AND a.id=%s",
        (tenant, case["refund_request_id"]),
    ).fetchone()
    if not execution or execution["workflow_version"] != 2:
        raise BusinessError(403, "seat_refund_execution_unproven")
    snapshot = execution["snapshot"]
    saved = (snapshot.get("procurement") or {}).get("refund") or {}
    proof = saved.get("proof")
    b2 = bool(case["review_id"])
    if (
        snapshot.get("onboarding_p5")
        or digest(snapshot) != execution["plan_hash"]
        or saved.get("policy") != ("seat_refund_b2" if b2 else "seat_refund_b1")
        or saved.get("order_id") != order_id
        or saved.get("amount_cents") != payload["amount_cents"]
        or saved.get("payment_receipt_key") != case["payment_receipt_key"]
        or not isinstance(proof, dict)
        or digest(proof) != payload["proof_digest"]
        or saved.get("proof_digest") != payload["proof_digest"]
    ):
        raise BusinessError(403, "seat_refund_frozen_proof_mismatch")
    try:
        [frozen] = snapshot["plan"]["steps"]
        step = PlanStep.model_validate(frozen)
        [entry] = execution["journal"]["steps"]
        if (
            step.operation != "money.refund"
            or step.depends_on
            or step.arguments != payload
            or entry.get("operation") != step.operation
            or entry.get("step_id") != step.id
            or entry.get("key") != key
            or entry.get("status") != "running"
            or key
            != idempotency_key(tenant, execution["id"], execution["plan_hash"], step, payload)
        ):
            raise ValueError("invalid refund execution")
    except (ValueError, KeyError, TypeError) as exc:
        raise BusinessError(403, "seat_refund_execution_unproven") from exc

    order = state["orders"].get(order_id)
    if not order or not order.get("quote"):
        raise BusinessError(409, "seat_refund_original_order_unproven")
    source = cursor.execute(
        "SELECT a.*,r.journal FROM approval_requests a JOIN execution_runs r ON r.request_id=a.id "
        "WHERE a.tenant=%s AND a.id=%s FOR SHARE OF a",
        (tenant, case["source_request_id"]),
    ).fetchone()
    payment_key = case["payment_receipt_key"]
    payment = cursor.execute(
        "SELECT r.response,l.amount_cents FROM mockcorp_receipts r JOIN mockcorp_ledger l "
        "ON l.tenant=r.tenant AND l.idempotency_key=r.key WHERE r.tenant=%s AND r.key=%s "
        "AND r.status_code=201 AND l.operation='money.create_order' AND l.order_id=%s",
        (tenant, payment_key, order_id),
    ).fetchone()
    if (
        not source
        or source["workflow_version"] != 2
        or source["snapshot"].get("onboarding_p5")
        or not source["snapshot"].get("procurement")
        or source["plan_hash"] != case["source_plan_hash"]
        or digest(source["snapshot"]) != source["plan_hash"]
        or not payment
        or payment["response"].get("operation") != "money.create_order"
        or payment["response"].get("dry_run") is not False
        or payment["amount_cents"] != -order["total_cents"]
        or order.get("currency") != "CNY"
        or order["total_cents"] <= 0
    ):
        raise BusinessError(409, "seat_refund_original_payment_unproven")
    paid = payment["response"].get("result") or {}
    if any(
        paid.get(k) != order.get(k)
        for k in (
            "id",
            "item",
            "quantity",
            "unit_price_cents",
            "total_cents",
            "currency",
            "purchased_at",
            "quote",
        )
    ) or not any(
        e.get("key") == payment_key
        and e.get("operation") == "money.create_order"
        and e.get("status") == "succeeded"
        and not e.get("outcome_unknown")
        and (e.get("result") or {}).get("id") == order_id
        for e in source["journal"].get("steps", [])
    ):
        raise BusinessError(409, "seat_refund_original_payment_unproven")

    refund, pending, active, claims = locked_refund_capacity(
        cursor.connection, tenant, state, order
    )
    selected = [c for c in claims if str(c["case_id"]) == case_id]
    if not selected or any(c["state"] != "reserved" for c in selected) or refund.blocked:
        raise BusinessError(409, "seat_refund_claim_changed")
    units = sum(c["units"] for c in selected)
    unassigned = sum(c["units"] for c in selected if c["seat_id"] is None)
    seats = sorted(
        (
            {k: c[k] for k in ("seat_id", "asset_request_id", "stop_receipt_key")}
            for c in selected
            if c["seat_id"] is not None
        ),
        key=lambda c: c["seat_id"],
    )
    if units != case["seat_units"] or units != unassigned + len(seats):
        raise BusinessError(409, "seat_refund_claim_changed")
    if (
        not isinstance(paid.get("unit_price_cents"), int)
        or paid["unit_price_cents"] * paid["quantity"] != paid["total_cents"]
        or not 0
        < payload["amount_cents"]
        <= min(
            case["cap_cents"],
            units * paid["unit_price_cents"],
            paid["total_cents"] - order["refunded_cents"],
        )
    ):
        raise BusinessError(409, "seat_refund_amount_exceeds_cap")
    # Include unresolved binds, while deduplicating successful receipts against occupied seats.
    if (
        refund.refunded_count
        + len(active)
        + pending
        + _bind_reservations(cursor.connection, tenant, order_id)
        > order["quantity"]
    ):
        raise BusinessError(409, "seat_refund_capacity_changed")
    decision = dict(
        decision_actor=None, decision_reason=None, decision_at=None, review_version=None
    )
    if b2:
        review = cursor.execute(
            "SELECT * FROM procurement_manual_reviews WHERE tenant=%s AND id=%s FOR SHARE",
            (tenant, case["review_id"]),
        ).fetchone()
        if (
            not review
            or review["status"] != "approved"
            or review["execution_request_id"] != execution["id"]
            or review["approved_cents"] != payload["amount_cents"]
            or not review["decision_actor"]
            or not review["decision_at"]
            or review["decision_actor"] in {case["requester"], source["requester"]}
        ):
            raise BusinessError(403, "seat_refund_decision_unproven")
        decision.update(
            decision_actor=review["decision_actor"],
            decision_reason=review["decision_reason"],
            decision_at=review["decision_at"].astimezone(UTC).isoformat(),
            review_version=review["version"],
        )
        _verify_stops(cursor.connection, state, order, case, seats)
    elif (
        seats
        or any(s["order_id"] == order_id for s in state["seats"].values())
        or datetime.now(UTC) - datetime.fromisoformat(paid["purchased_at"]) > timedelta(days=7)
        or payload["amount_cents"] != units * paid["unit_price_cents"]
    ):
        raise BusinessError(409, "seat_refund_manual_review_required")
    expected = {
        "case_id": case_id,
        "source_request_id": source["id"],
        "source_plan_hash": source["plan_hash"],
        "order_id": order_id,
        "payment_receipt_key": payment_key,
        "seat_units": units,
        "cap_cents": case["cap_cents"],
        "amount_cents": payload["amount_cents"],
        "unassigned_count": unassigned,
        "seats": seats,
        "review_id": case["review_id"],
        **decision,
    }
    if expected != proof:
        raise BusinessError(409, "seat_refund_frozen_proof_mismatch")
    return units, [s["seat_id"] for s in seats]


def _verify_stops(conn, state, order, case, seats):
    import asyncio

    from core.errors import ApprovalError
    from core.procurement.seat_refund_reviews import verify_stop
    from core.tools.provider_auth import _ReadConnection

    async def check():
        saved = {"value": order, "seats": state["seats"]}
        reader = _ReadConnection(conn)
        for seat in seats:
            await verify_stop(reader, case, seat, saved)

    if seats:
        try:
            asyncio.run(check())
        except ApprovalError as exc:
            raise BusinessError(exc.status, exc.detail) from exc


def _bind_reservations(conn, tenant, order_id, *, excluding=None):
    import asyncio

    from core.errors import ApprovalError
    from core.procurement.intake import license_usage
    from core.tools.provider_auth import _ReadConnection

    try:
        usage = asyncio.run(
            license_usage(_ReadConnection(conn), tenant, [order_id], exclude_request_id=excluding)
        )
    except ApprovalError as exc:
        raise BusinessError(exc.status, exc.detail) from exc
    return usage[order_id]["reserved"]


class MockCorp:
    def __init__(self, store: Store, settings: MockSettings):
        self.store = store
        self.settings = settings

    def compensate(
        self, tenant, source_key, operation, *, key, actor=None, fault=None, dry_run=False
    ):
        if key != compensation_key(source_key):
            return error_reply(409, "compensation_key_mismatch")
        fingerprint = hashlib.sha256(json.dumps([source_key, operation]).encode()).hexdigest()
        lost_response = False

        def handle(state, receipt, source, conn=None):
            nonlocal lost_response
            if receipt:
                if receipt["fingerprint"] != fingerprint:
                    return Outcome(error_reply(409, "idempotency_key_conflict"))
                if dry_run:
                    return Outcome(error_reply(409, "compensation_already_applied"))
                return Outcome(
                    Reply(receipt["status"], receipt["body"], {"Idempotency-Replayed": "true"}),
                    log=LogEntry(replayed=True),
                )
            try:
                if fault:
                    if not self.settings.faults_enabled:
                        raise BusinessError(403, "fault_injection_disabled")
                    if fault not in {"429", "500", "timeout_after_commit"}:
                        raise BusinessError(422, "unsupported_fault")
                    if fault in {"429", "500"}:
                        raise BusinessError(int(fault), "injected_" + fault, retryable=True)
                    if dry_run:
                        raise BusinessError(422, "fault_requires_commit")
                if (
                    conn is not None
                    and source
                    and operation in {"money.create_order", "money.bind_seat"}
                ):
                    original = source["result"]
                    order_id = (
                        original["id"]
                        if operation == "money.create_order"
                        else original["order_id"]
                    )
                    order = state["orders"].get(order_id)
                    if order and order.get("quote"):
                        availability, _, _, claims = locked_refund_capacity(
                            conn, tenant, state, order
                        )
                        if operation == "money.create_order":
                            blocked = claims or availability.refunded_count
                        else:
                            blocked = any(q["seat_id"] == original["id"] for q in claims)
                        if blocked:
                            raise BusinessError(409, "seat_refund_order_has_claims")
                result, diff = compensate(
                    state,
                    source,
                    operation,
                    quote_secret=self.settings.provider_grant_secret.get_secret_value(),
                    tenant=tenant,
                )
                lost_response = fault == "timeout_after_commit"
                return Outcome(
                    Reply(
                        200,
                        {
                            "operation": "saga.compensate",
                            "dry_run": dry_run,
                            "result": {"id": result["id"]},
                            "diff": diff,
                        },
                    ),
                    persist=not dry_run,
                    fingerprint=fingerprint,
                    log=LogEntry(dry_run=dry_run, result_id=result["id"]),
                )
            except BusinessError as exc:
                return Outcome(
                    error_reply(exc.status, exc.code, retryable=exc.retryable),
                    log=LogEntry(error_code=exc.code, dry_run=dry_run),
                )

        options = {"transaction_context": True} if isinstance(self.store, PostgresStore) else {}
        reply = self.store.transact(
            tenant,
            key,
            handle,
            source_key=source_key,
            operation="saga.compensate",
            actor=actor,
            **options,
        )
        if lost_response:
            time.sleep(self.settings.fault_delay_s)
            return error_reply(504, "injected_timeout_after_commit", retryable=True)
        return reply

    def execute(
        self,
        tenant: str,
        operation: str,
        payload: dict,
        *,
        key: str | None,
        dry_run: bool = False,
        fault: str | None = None,
        actor: str | None = None,
        transaction_guard=None,
    ) -> Reply:
        if not dry_run and key is None:
            return error_reply(400, "idempotency_key_required")
        fingerprint = hashlib.sha256(
            json.dumps(
                {"operation": operation, "payload": payload},
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        delay = False
        lost_response = False

        def handle(state: dict, receipt: dict | None, conn=None) -> Outcome:
            nonlocal delay, lost_response
            if receipt is not None:
                if receipt["fingerprint"] != fingerprint:
                    return Outcome(
                        error_reply(409, "idempotency_key_conflict"),
                        log=LogEntry(replayed=True, error_code="idempotency_key_conflict"),
                    )
                return Outcome(
                    Reply(receipt["status"], receipt["body"], {"Idempotency-Replayed": "true"}),
                    log=LogEntry(replayed=True, result_id=_result_id(receipt["body"])),
                )
            try:
                if transaction_guard is not None:
                    transaction_guard(conn)
                if fault:
                    if not self.settings.faults_enabled:
                        raise BusinessError(403, "fault_injection_disabled")
                    special = BUSINESS_FAULTS.get(fault)
                    if fault not in COMMON_FAULTS and (
                        special is None or operation not in special[0]
                    ):
                        raise BusinessError(422, "unsupported_fault")
                    if dry_run and fault == "timeout_after_commit":
                        raise BusinessError(422, "fault_requires_commit")
                    delay = fault in {"slow", "timeout", "timeout_after_commit", "approval_timeout"}
                    if fault in {"500", "429", "timeout"}:
                        code = {"500": 500, "429": 429, "timeout": 504}[fault]
                        raise BusinessError(code, f"injected_{fault}", retryable=True)
                    if special and fault != "partial_success":
                        raise BusinessError(special[1], fault, retryable=special[1] in {429, 504})
                pending = 0
                units = None
                seat_refund = operation == "money.refund" and any(
                    payload.get(k) for k in ("case_id", "review_id", "proof_digest")
                )
                if seat_refund:
                    from psycopg.rows import dict_row

                    if conn is None or transaction_guard is None or not key:
                        raise BusinessError(403, "seat_refund_v2_grant_required")
                    with conn.cursor(row_factory=dict_row) as cursor:
                        units = _seat_refund(cursor, state, tenant, payload, key)
                elif conn is not None and operation in {"money.refund", "money.bind_seat"}:
                    order = state["orders"].get(payload["order_id"])
                    if order and order.get("quote"):
                        availability, pending, _, claims = locked_refund_capacity(
                            conn, tenant, state, order
                        )
                        if operation == "money.refund" and (claims or availability.refunded_count):
                            raise BusinessError(409, "seat_refund_order_has_claims")
                        if operation == "money.bind_seat" and claims:
                            own = conn.execute(
                                "SELECT a.id FROM execution_runs r JOIN approval_requests a "
                                "ON a.id=r.request_id WHERE a.tenant=%s AND EXISTS (SELECT 1 "
                                "FROM jsonb_array_elements(r.journal->'steps') j "
                                "WHERE j->>'key'=%s AND j->>'operation'='money.bind_seat')",
                                (tenant, key),
                            ).fetchone()
                            pending += _bind_reservations(
                                conn, tenant, order["id"], excluding=own[0] if own else None
                            )
                result, diff, status = apply(
                    state,
                    operation,
                    payload,
                    partial=fault == "partial_success",
                    quote_secret=self.settings.provider_grant_secret.get_secret_value(),
                    tenant=tenant,
                    pending_seats=pending,
                    refund_units=units,
                )
                if units is not None and not dry_run:
                    conn.execute(
                        "UPDATE procurement_seat_refund_claims SET state='refunded' "
                        "WHERE tenant=%s AND case_id=%s AND state='reserved'",
                        (tenant, payload["case_id"]),
                    )
                    conn.execute(
                        "UPDATE procurement_seat_refund_cases SET status='refunded', "
                        "version=version+1,updated_at=now() WHERE tenant=%s AND id=%s",
                        (tenant, payload["case_id"]),
                    )
                lost_response = fault == "timeout_after_commit"
                return Outcome(
                    Reply(
                        200 if dry_run else status,
                        {
                            "operation": operation,
                            "dry_run": dry_run,
                            "result": result,
                            "diff": diff,
                        },
                        {"Idempotency-Replayed": "false"},
                    ),
                    persist=not dry_run,
                    fingerprint=fingerprint,
                    log=LogEntry(dry_run=dry_run, result_id=_result_id(result)),
                )
            except BusinessError as exc:
                return Outcome(
                    error_reply(exc.status, exc.code, retryable=exc.retryable),
                    log=LogEntry(dry_run=dry_run, error_code=exc.code),
                )

        locked_money = isinstance(self.store, PostgresStore) and operation in {
            "money.bind_seat",
            "money.refund",
        }
        options = {"transaction_context": True} if locked_money or transaction_guard else {}
        reply = self.store.transact(
            tenant, None if dry_run else key, handle, operation=operation, actor=actor, **options
        )
        # 不在睡眠期间持有数据库锁；提交后响应丢失可由另一个请求立即重放恢复。
        if delay:
            time.sleep(self.settings.fault_delay_s)
        if lost_response:
            return error_reply(504, "injected_timeout_after_commit", retryable=True)
        return reply
