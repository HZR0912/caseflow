"""Close a procurement workflow without settling or modifying supplier effects."""

import time
from asyncio import sleep
from hashlib import sha256

import psycopg
from core.errors import ApprovalError
from core.memory.organization import ensure_active_member
from core.tools.preview_auth import digest
from psycopg.errors import LockNotAvailable
from psycopg.types.json import Jsonb

CLOSED = "reconciliation_already_closed"
ACTIVE = ("queued", "running", "retry_waiting", "compensating", "compensation_waiting")
PRE_APPROVAL = ("submitted", "awaiting_approval", "pending_assignment")
ACTIVE_ERROR = "procurement_manual_close_execution_active"
INELIGIBLE = "procurement_manual_close_not_eligible"
BUSY = "approval_busy_retry"


def parent_link(child, parent):
    """SQL fragment; the identifiers/expressions are internal constants only."""
    return f"""(
        {child}.snapshot #>> '{{procurement,refund}}' IS NULL
        AND (
            {child}.snapshot #>> '{{procurement,source_revision,parent_id}}' = {parent}
            OR {child}.snapshot #>> '{{procurement,source_demand,request_id}}' = {parent}
            OR EXISTS (SELECT 1 FROM procurement_revisions link
                       WHERE link.tenant={child}.tenant AND link.request_id={child}.id
                       AND link.parent_request_id={parent}
                       AND link.reason <> 'refund_for_original_payment')
        )
    )"""


def ancestor_query(seed, result):
    return f"""
        WITH RECURSIVE ancestors(target, id, tenant) AS (
            {seed}
            UNION
            SELECT ancestry.target, parent.id, parent.tenant FROM ancestors ancestry
            JOIN approval_requests child ON child.id=ancestry.id AND child.tenant=ancestry.tenant
            JOIN approval_requests parent ON parent.tenant=ancestry.tenant AND parent.id<>child.id
            AND {parent_link("child", "parent.id")}
        )
        {result}
    """


CLOSED_OUTCOME_SQL = (
    "NOT EXISTS ("
    + ancestor_query(
        "SELECT a.id, a.id, a.tenant",
        "SELECT 1 FROM ancestors x JOIN procurement_manual_closures mc "
        "ON mc.request_id=x.id AND mc.tenant=x.tenant",
    )
    + ")"
)


async def load_manual_closures(conn, tenant, request_ids):
    if not request_ids:
        return {}
    rows = await (
        await conn.execute(
            ancestor_query(
                "SELECT id, id, tenant FROM approval_requests WHERE tenant=%s AND id=ANY(%s)",
                "SELECT DISTINCT ON (x.target) x.target, mc.* FROM ancestors x "
                "JOIN procurement_manual_closures mc ON mc.request_id=x.id AND mc.tenant=x.tenant "
                "ORDER BY x.target, (mc.request_id=x.target) DESC, mc.closed_at, mc.request_id",
            ),
            (tenant, list(request_ids)),
        )
    ).fetchall()
    return {row["target"]: row for row in rows}


async def load_manual_closure(conn, tenant, request_id):
    return (await load_manual_closures(conn, tenant, [request_id])).get(request_id)


async def require_open(conn, tenant, request_id):
    if await load_manual_closure(conn, tenant, request_id):
        raise ApprovalError(409, CLOSED)


async def visible_batch_ids(service, subject, root_id):
    async with service.connection() as conn:
        saved = await (
            await conn.execute(
                "SELECT closure_snapshot FROM procurement_manual_closures "
                "WHERE tenant=%s AND request_id=%s",
                (subject.tenant, root_id),
            )
        ).fetchone()
        if not saved:
            return None
        batch_ids = sorted(
            {
                seat["batch_request_id"]
                for seat in saved["closure_snapshot"]["seats"]
                if seat.get("batch_request_id") and seat["batch_request_id"] != root_id
            }
        )
        if not batch_ids:
            return set()
        rows = await (
            await conn.execute(
                "SELECT * FROM approval_requests WHERE tenant=%s AND id=ANY(%s)",
                (subject.tenant, batch_ids),
            )
        ).fetchall()
    visible = set()
    for row in rows:
        try:
            await service.readable(row, subject)
        except ApprovalError as exc:
            if exc.status not in {403, 404}:
                raise
        else:
            visible.add(row["id"])
    return visible


async def project(conn, subject, saved, *, visible_batches: set[str] | None = None):
    from core.procurement.intake import directory_people

    snapshot = saved["closure_snapshot"]
    visible_batches = visible_batches or set()
    seats = []
    for seat in snapshot["seats"]:
        batch_id = seat.get("batch_request_id")
        if batch_id and batch_id != saved["request_id"] and batch_id not in visible_batches:
            seat = dict(seat, batch_request_id=None, person_id=None)
        seats.append(seat)
    people = sorted({s["person_id"] for s in seats if s["person_id"]})
    display = {}
    if people:
        _, rows = await directory_people(conn, subject, person_ids=people)
        display = {row["id"]: row["display_name"] for row in rows}
    receipts = await (
        await conn.execute(
            "SELECT batch_request_id,step_id,order_id,item_id,person_id,seat_id,"
            "delivered_at,received_at,recorded_by FROM procurement_late_receipts "
            "WHERE tenant=%s AND request_id=%s ORDER BY id",
            (saved["tenant"], saved["request_id"]),
        )
    ).fetchall()
    for index, receipt in enumerate(receipts):
        batch_id = receipt["batch_request_id"]
        if batch_id != saved["request_id"] and batch_id not in visible_batches:
            receipt = dict(
                receipt, batch_request_id=None, person_id=None, step_id=None, seat_id=None
            )
        person = receipt["person_id"]
        receipts[index] = dict(receipt, display_name=display.get(person) or person)
    return {
        "actor": saved["actor"],
        "reason": saved["reason"],
        "closed_at": saved["closed_at"],
        **snapshot,
        "seats": [
            dict(seat, display_name=display.get(seat["person_id"]) or seat["person_id"])
            for seat in seats
        ],
        "current_delivered_seats": snapshot["delivered_seats"] + len(receipts),
        "current_unverified_seats": snapshot["unverified_seats"] - len(receipts),
        "late_receipts": receipts,
    }


async def is_root(conn, row):
    snapshot = row["snapshot"]
    context = snapshot.get("procurement")
    return bool(
        row["workflow_version"] == 2
        and context
        and not snapshot.get("onboarding_p5")
        and not any(
            context.get(key)
            for key in (
                "source_revision",
                "source_demand",
                "allocation_order_id",
                "refund",
            )
        )
        and not await (
            await conn.execute(
                "SELECT 1 FROM procurement_revisions WHERE tenant=%s AND request_id=%s",
                (row["tenant"], row["id"]),
            )
        ).fetchone()
    )


async def family(conn, row):
    return await (
        await conn.execute(
            f"""
            WITH RECURSIVE descendants(id, path) AS (
                SELECT %s::text, ARRAY[%s::text]
                UNION
                SELECT child.id, d.path || child.id FROM descendants d
                JOIN approval_requests child ON child.tenant=%s AND NOT child.id=ANY(d.path)
                AND {parent_link("child", "d.id")}
            )
            SELECT a.*, j.status AS job_status, run.journal FROM descendants d
            JOIN approval_requests a ON a.id=d.id
            LEFT JOIN background_jobs j ON j.request_id=a.id
            LEFT JOIN execution_runs run ON run.request_id=a.id
            ORDER BY cardinality(d.path), a.id
            """,
            (row["id"], row["id"], row["tenant"]),
        )
    ).fetchall()


def execution_active(rows):
    return any(
        any(
            status in (*ACTIVE, *PRE_APPROVAL)
            for status in (
                row["status"],
                row["job_status"],
                (row["journal"] or {}).get("status"),
            )
        )
        for row in rows
    )


async def lock_execution(conn, request_id):
    # Same lock key as ApprovalService.locked_session, scoped to this transaction.
    key = int.from_bytes(sha256(request_id.encode()).digest()[:8], signed=True)
    locked = await (
        await conn.execute("SELECT pg_try_advisory_xact_lock(%s) AS locked", (key,))
    ).fetchone()
    if not locked["locked"]:
        raise ApprovalError(409, ACTIVE_ERROR)


async def capture(conn, service, root, rows):
    from core.graph.contracts import Ref
    from core.procurement.intake import binding_recipient
    from core.procurement.receipt_evidence import AllocationEvidence, inspect_effects, quote_items

    proofs = {}
    paid = {}
    verified = {}
    pending = []
    has_unknown = False
    for row in rows:
        context = row["snapshot"].get("procurement") or {}
        if not context or context.get("refund"):
            continue
        evidence = AllocationEvidence()
        parent = (context.get("source_revision") or {}).get("parent_id")
        proof, _ = await inspect_effects(
            conn,
            service,
            row,
            proofs.get(parent),
            allocation=True,
            evidence=evidence,
        )
        proofs[row["id"]] = proof
        has_unknown |= any(
            entry.get("outcome_unknown") and entry["step_id"] not in evidence.settled
            for entry in (row["journal"] or {}).get("steps", [])
        )
        root_id = root["id"]
        for order in proof["orders"]:
            if order["source_id"] == root_id:
                paid[order["item_id"]] = order["order_id"]
        for seat in proof["seats"]:
            if seat["source_id"] != row["id"]:
                continue
            item = seat["item_id"]
            person = binding_recipient(row["snapshot"], item, seat["identity_user_id"])
            if person:
                verified.setdefault(
                    (seat["order_id"], item, person),
                    _seat("delivered", person, seat["order_id"], item, row["id"]),
                )
        reused = {line["order_id"]: line["item_id"] for line in context.get("reused_licenses", [])}
        quotes = dict(quote_items(context))
        for step, _ in evidence.pending_bindings:
            order = step.arguments.get("order_id")
            item = next((k for k, v in paid.items() if v == order), None)
            if isinstance(order, Ref):
                item = quotes.get(order.step)
                order = paid.get(item)
            elif item is None:
                item = reused.get(order)
            if item:
                person = binding_recipient(row["snapshot"], item, step.arguments.get("user_id"))
                if person:
                    pending.append(_seat("unverified_at_closure", person, order, item, row["id"]))

    original = root["snapshot"]["procurement"]
    targets = {
        (paid.get(line["item_id"]), line["item_id"]): line["quantity"]
        for line in original["quotes"]
    }
    for line in original.get("reused_licenses", []):
        target = line["order_id"], line["item_id"]
        targets[target] = targets.get(target, 0) + line["quantity"]
    expected = sum(targets.values())
    seats = []
    for (order, item), quantity in targets.items():
        delivered = [seat for key, seat in verified.items() if key[:2] == (order, item)]
        if len(delivered) > quantity:
            raise ApprovalError(409, "procurement_manual_close_evidence_conflict")
        people = {seat["person_id"] for seat in delivered}
        slots = delivered[:]
        for seat in pending:
            if len(slots) == quantity:
                break
            if (seat["order_id"], seat["item_id"]) == (order, item) and seat[
                "person_id"
            ] not in people:
                people.add(seat["person_id"])
                slots.append(seat)
        slots.extend(
            _seat("unverified_at_closure", None, order, item, None)
            for _ in range(quantity - len(slots))
        )
        seats.extend(slots)
    delivered = sum(seat["status"] == "delivered" for seat in seats)
    orders = sorted({order for order, _ in targets if order is not None})
    if not (paid or delivered or pending or has_unknown):
        raise ApprovalError(409, INELIGIBLE)
    if delivered == expected and not has_unknown and not pending:
        raise ApprovalError(409, "procurement_manual_close_not_required")
    return dict(
        expected_seats=expected,
        delivered_seats=delivered,
        unverified_seats=expected - delivered,
        orders=orders,
        seats=seats,
    )


def _seat(status, person, order, item, batch):
    return dict(
        status=status, person_id=person, order_id=order, item_id=item, batch_request_id=batch
    )


async def can_close(conn, row, result, *, can_resolve: bool = False):
    if not can_resolve or row["status"] in PRE_APPROVAL:
        return False
    if not (
        result.get("orders")
        or result.get("delivered_seats", 0) > 0
        or result.get("pending_verification_seats", 0) > 0
        or result.get("unknown_steps")
    ):
        return False
    if not (
        result.get("expected_seats", 0) > result.get("delivered_seats", 0)
        or any(
            result.get(key)
            for key in ("pending_seats", "pending_verification_seats", "unknown_steps")
        )
    ):
        return False
    if not await is_root(conn, row):
        return False
    return not execution_active(await family(conn, row))


async def _authorize(service, subject, request_id, conn=None):
    if conn is None:
        async with service.connection() as conn:
            return await _authorize(service, subject, request_id, conn=conn)
    live = service.current_subject(subject.id, subject.tenant)
    if live is None or not live.active:
        raise ApprovalError(403, "subject_inactive")
    if not await service.permitted(live, "approval.resolve"):
        raise ApprovalError(403, "procurement_manual_close_forbidden")
    await ensure_active_member(conn, live)
    row = await service.row(conn, request_id, live)
    try:
        await service.readable(row, live, conn=conn)
    except ApprovalError as exc:
        if exc.status not in {403, 404} or exc.detail == "subject_inactive":
            raise
        raise ApprovalError(404, "approval_not_found") from exc
    return live


async def close(service, subject, request_id, reason, key):
    reason = reason.strip()
    if not reason or "cf7:" in reason:
        raise ApprovalError(422, "procurement_manual_close_reason_invalid")
    input_hash = digest({"request_id": request_id, "reason": reason})
    deadline = time.monotonic() + 30.0
    while True:
        try:
            try:
                async with service.connection() as conn:
                    try:
                        if not service.ready:
                            async with service.locked_session(conn, None):
                                pass
                        live = await _authorize(service, subject, request_id, conn=conn)
                        async with (
                            service.locked_session(conn, f"procurement-manual-close:{request_id}"),
                            conn.transaction(),
                        ):
                            await _record(conn, service, live, request_id, reason, key, input_hash)
                    except LockNotAvailable as exc:
                        raise ApprovalError(409, BUSY) from exc
                    finally:
                        # Release session advisory locks before the connection returns to the pool.
                        if getattr(service, "_caller_connection", None) is None and not conn.closed:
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
            # Retry authorization only after releasing the connection and all locks.
            await sleep(0.05)
        else:
            break
    return await service.get(request_id, live)


async def _require_local_access(conn, service, row, authorized):
    live = service.current_subject(authorized.id, authorized.tenant)
    if live is None or not live.active:
        raise ApprovalError(403, "subject_inactive")
    if live != authorized:
        raise ApprovalError(409, BUSY)
    await conn.execute(
        "SELECT id FROM org_members WHERE tenant=%s AND id=%s FOR SHARE NOWAIT",
        (live.tenant, live.id),
    )
    await conn.execute(
        "SELECT id FROM org_departments WHERE tenant=%s ORDER BY id FOR SHARE NOWAIT",
        (live.tenant,),
    )
    await ensure_active_member(conn, live)
    if row["requester"] != live.id and not await service._in_visibility_scope(conn, row, live):
        raise ApprovalError(404, "approval_not_found")


async def _record(conn, service, subject, request_id, reason, key, input_hash):
    from core.graph import stages

    key_lock = await (
        await conn.execute(
            "SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS locked",
            ("procurement-close-key:" + digest([subject.tenant, subject.id, key]),),
        )
    ).fetchone()
    if not key_lock["locked"]:
        raise ApprovalError(409, BUSY)
    row = await (
        await conn.execute(
            "SELECT * FROM approval_requests WHERE id=%s AND tenant=%s FOR UPDATE NOWAIT",
            (request_id, subject.tenant),
        )
    ).fetchone()
    if not row:
        raise ApprovalError(404, "approval_not_found")
    await _require_local_access(conn, service, row, subject)
    prior = await (
        await conn.execute(
            "SELECT input_hash FROM procurement_manual_closures "
            "WHERE tenant=%s AND actor=%s AND operation_key=%s",
            (subject.tenant, subject.id, key),
        )
    ).fetchone()
    if prior:
        if prior["input_hash"] != input_hash:
            raise ApprovalError(409, "procurement_manual_close_key_conflict")
        return
    await lock_execution(conn, request_id)
    if not await is_root(conn, row):
        raise ApprovalError(409, "procurement_manual_close_root_required")
    if row["status"] in PRE_APPROVAL:
        raise ApprovalError(409, INELIGIBLE)
    if await load_manual_closure(conn, subject.tenant, request_id):
        raise ApprovalError(409, "procurement_manual_close_already_closed")

    # A successor can appear while acquiring its parent's execution lock.
    locked = {request_id}
    while True:
        rows = await family(conn, row)
        unlocked = {child["id"] for child in rows} - locked
        if not unlocked:
            break
        for child_id in sorted(unlocked):
            await lock_execution(conn, child_id)
        locked.update(unlocked)
    if execution_active(rows):
        raise ApprovalError(409, ACTIVE_ERROR)
    snapshot = await capture(conn, service, row, rows)
    await conn.execute(
        "INSERT INTO procurement_manual_closures "
        "(request_id,tenant,actor,reason,operation_key,input_hash,closure_snapshot) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (request_id, subject.tenant, subject.id, reason, key, input_hash, Jsonb(snapshot)),
    )
    counts = {k: snapshot[k] for k in ("expected_seats", "delivered_seats", "unverified_seats")}
    await stages.event(
        conn, row, "procurement_manual_close", "manually_closed", actor=subject.id, **counts
    )
    await service.audit.append(
        conn,
        subject.tenant,
        f"user:{subject.id}",
        "procurement.manual_close",
        counts,
        request_id=request_id,
    )
