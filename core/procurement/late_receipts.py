"""Record locally proven supplier receipts without altering a closed workflow."""

import time
from asyncio import sleep
from datetime import datetime

import psycopg
from apps.mockcorp.models import BindSeat
from core.errors import ApprovalError
from core.graph.contracts import Ref
from core.memory.organization import ensure_active_member
from core.procurement.allocation_verification import journal_outputs
from core.procurement.intake import binding_recipient
from core.procurement.manual_closure import BUSY, _require_local_access, family
from core.procurement.receipt_evidence import ambiguous, binding_target, current_effect
from core.tools.execution import idempotency_key
from core.tools.preview_auth import digest
from cryptography.fernet import InvalidToken
from psycopg.errors import LockNotAvailable

BIND = "money.bind_seat"
FORBIDDEN = "procurement_late_receipt_forbidden"
NOT_CLOSED = "procurement_late_receipt_not_closed"


async def _authorize(conn, service, subject, request_id):
    live = service.current_subject(subject.id, subject.tenant)
    if live is None or not live.active:
        raise ApprovalError(403, "subject_inactive")
    if not await service.permitted(live, "approval.resolve", request_id):
        raise ApprovalError(403, FORBIDDEN)
    await ensure_active_member(conn, live)
    row = await service.row(conn, request_id, live)
    try:
        await service.readable(row, live, conn=conn)
    except ApprovalError as exc:
        if exc.status not in {403, 404} or exc.detail == "subject_inactive":
            raise
        raise ApprovalError(404, "approval_not_found") from exc
    return live


async def record(service, subject, request_id):
    deadline = time.monotonic() + 30.0
    while True:
        try:
            async with service.connection() as conn:
                if not service.ready:
                    async with service.locked_session(conn, None):
                        pass
                live = await _authorize(conn, service, subject, request_id)
                try:
                    async with (
                        service.locked_session(conn, f"procurement-late-receipt:{request_id}"),
                        conn.transaction(),
                    ):
                        result = await _record(conn, service, live, request_id)
                except LockNotAvailable as exc:
                    raise ApprovalError(409, BUSY) from exc
                finally:
                    if not conn.closed:
                        try:
                            await conn.execute("SELECT pg_advisory_unlock_all()")
                        except BaseException:
                            await conn.close()
                            raise
        except psycopg.Error as exc:
            raise ApprovalError(503, "approval_storage_unavailable") from exc
        except ApprovalError as exc:
            if exc.detail != BUSY or time.monotonic() >= deadline:
                raise
            # Never sleep or reauthorize while holding the connection or locks.
            await sleep(0.05)
        else:
            break
    return {**await service.get(request_id, live), "late_receipt_result": result}


def _candidates(service, batch, snapshot):
    frozen = batch["snapshot"]
    journal = batch["journal"]
    if not frozen.get("procurement") or frozen.get("onboarding_p5") or not journal:
        return
    try:
        plan = service.cipher.open(batch["execution_payload"], batch["tenant"], batch["id"])
        if digest(frozen) != batch["plan_hash"] or digest(
            plan.model_dump(mode="json", exclude_unset=True)
        ) != frozen.get("execution_plan_hash"):
            return
        outputs = journal_outputs(journal)
    except (InvalidToken, ValueError, KeyError, TypeError, AttributeError):
        return
    for step in plan.steps:
        if step.operation != BIND:
            continue
        entries = [entry for entry in journal["steps"] if entry.get("step_id") == step.id]
        if len(entries) != 1 or entries[0].get("operation") != BIND or not ambiguous(entries[0]):
            continue
        try:
            args = BindSeat.model_validate(
                {
                    k: outputs[v.step][v.field] if isinstance(v, Ref) else v
                    for k, v in step.arguments.items()
                }
            ).model_dump(mode="json")
            key = idempotency_key(batch["tenant"], batch["id"], batch["plan_hash"], step, args)
            if entries[0].get("key") != key:
                continue
            order_id, item_id = binding_target(batch, step, outputs)
            if order_id != args["order_id"] or order_id not in snapshot["orders"]:
                continue
            person = binding_recipient(frozen, item_id, args["user_id"])
        except (ApprovalError, ValueError, KeyError, TypeError):
            continue
        if not person:
            continue
        matching = [
            seat
            for seat in snapshot["seats"]
            if (seat["order_id"], seat["item_id"], seat["person_id"]) == (order_id, item_id, person)
        ]
        if any(seat["status"] == "delivered" for seat in matching) or not any(
            seat["status"] == "unverified_at_closure" and seat["batch_request_id"] == batch["id"]
            for seat in matching
        ):
            continue
        yield step.id, args, key, item_id, person


async def _prove_receipt(conn, batch, args, key, item_id):
    receipt = await (
        await conn.execute(
            "SELECT fingerprint,status_code,response FROM mockcorp_receipts "
            "WHERE tenant=%s AND key=%s",
            (batch["tenant"], key),
        )
    ).fetchone()
    if not receipt:
        return None
    fingerprint = digest({"operation": BIND, "payload": args})
    response = receipt["response"]
    value = response.get("result") if isinstance(response, dict) else None
    if (
        not isinstance(value, dict)
        or receipt["status_code"] != 201
        or receipt["fingerprint"] != fingerprint
        or response.get("operation") != BIND
        or response.get("dry_run") is not False
        or value.get("order_id") != args["order_id"]
        or value.get("item") != item_id
        or value.get("user_id") != args["user_id"]
        or value.get("active") is not True
        or not isinstance(value.get("id"), str)
        or not value["id"]
    ):
        return None
    raw = value.get("delivered_at")
    delivered_at = None
    if raw is not None:
        if not isinstance(raw, str) or "T" not in raw:
            return None
        try:
            delivered_at = datetime.fromisoformat(raw)
        except ValueError:
            return None
        if delivered_at.utcoffset() is None:
            return None
    # The delivery timestamp is receipt metadata, not part of the seat state.
    seat_state = {field: data for field, data in value.items() if field != "delivered_at"}
    try:
        await current_effect(conn, batch, BIND, seat_state, key)
    except ApprovalError:
        return None
    return value["id"], fingerprint, delivered_at


async def _record(conn, service, subject, request_id):
    tenant = subject.tenant
    # Match the supplier's stock-first locking order; all evidence checks are local.
    await conn.execute(
        "SELECT tenant FROM mockcorp_state WHERE tenant=%s FOR SHARE NOWAIT", (tenant,)
    )
    row = await (
        await conn.execute(
            "SELECT * FROM approval_requests WHERE tenant=%s AND id=%s FOR UPDATE NOWAIT",
            (tenant, request_id),
        )
    ).fetchone()
    if not row:
        raise ApprovalError(404, "approval_not_found")
    await _require_local_access(conn, service, row, subject)
    closed = await (
        await conn.execute(
            "SELECT closure_snapshot FROM procurement_manual_closures "
            "WHERE tenant=%s AND request_id=%s FOR SHARE NOWAIT",
            (tenant, request_id),
        )
    ).fetchone()
    if not closed:
        raise ApprovalError(409, NOT_CLOSED)
    snapshot = closed["closure_snapshot"]
    existing = await (
        await conn.execute(
            "SELECT receipt_key FROM procurement_late_receipts WHERE tenant=%s AND request_id=%s",
            (tenant, request_id),
        )
    ).fetchall()
    keys = {receipt["receipt_key"] for receipt in existing}
    result = {"checked": 0, "recorded": 0, "duplicate": 0, "unmatched": 0}
    for batch in await family(conn, row):
        for step_id, args, key, item_id, person in _candidates(service, batch, snapshot):
            result["checked"] += 1
            if key in keys:
                result["duplicate"] += 1
                continue
            proof = await _prove_receipt(conn, batch, args, key, item_id)
            if not proof:
                result["unmatched"] += 1
                continue
            if snapshot["delivered_seats"] + len(keys) >= snapshot["expected_seats"]:
                raise ApprovalError(409, "procurement_late_receipt_capacity_exceeded")
            saved = await _save(
                conn, row, batch, subject, step_id, args, key, item_id, person, proof
            )
            if saved:
                keys.add(key)
                result["recorded"] += 1
                await _audit(conn, service, row, subject, saved["id"])
            else:
                result["unmatched"] += 1

    return result


async def _save(conn, row, batch, subject, step_id, args, key, item_id, person, proof):
    seat_id, fingerprint, delivered_at = proof
    # The FK would otherwise wait for a lock on a descendant request during insert.
    if batch["id"] != row["id"]:
        await conn.execute(
            "SELECT id FROM approval_requests WHERE tenant=%s AND id=%s FOR KEY SHARE NOWAIT",
            (row["tenant"], batch["id"]),
        )
    return await (
        await conn.execute(
            "INSERT INTO procurement_late_receipts "
            "(tenant,request_id,batch_request_id,step_id,order_id,item_id,person_id,identity_user_id,"
            "seat_id,receipt_key,receipt_fingerprint,delivered_at,recorded_by) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id",
            (
                row["tenant"],
                row["id"],
                batch["id"],
                step_id,
                args["order_id"],
                item_id,
                person,
                args["user_id"],
                seat_id,
                key,
                fingerprint,
                delivered_at,
                subject.id,
            ),
        )
    ).fetchone()


async def _audit(conn, service, row, subject, late_receipt_id):
    from core.graph import stages

    # Public activity history needs no batch identifiers or supplier credentials.
    details = {"late_receipt_id": late_receipt_id}
    await stages.event(
        conn,
        row,
        f"procurement_late_receipt:{late_receipt_id}",
        "recorded",
        actor=subject.id,
        **details,
    )
    await service.audit.append(
        conn,
        row["tenant"],
        f"user:{subject.id}",
        "procurement.late_receipt",
        details,
        request_id=row["id"],
    )
