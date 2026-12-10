"""Settle the original key of an interrupted paid-seat allocation, without supplier writes."""

from dataclasses import dataclass, replace

from core.errors import ApprovalError
from core.graph import stages
from core.graph.contracts import PlanStep
from core.memory.organization import ensure_active_member
from core.procurement.delivery import persist_effects, summary
from core.procurement.receipt_evidence import (
    VERIFIED_DELIVERED,
    VERIFIED_NOT_COMMITTED,
    AllocationEvidence,
    allocation_checks,
    ambiguous,
    binding_target,
    current_effect,
    step_result,
)
from core.procurement.seat_capacity import refund_state
from core.tools.execution import ALLOCATION_OUTCOME_UNKNOWN
from core.tools.gateway import ToolResult
from core.tools.grant import GrantError
from core.tools.payload import ConstrainedExecutionGrant
from cryptography.fernet import InvalidToken

UNAVAILABLE = "procurement_allocation_verification_unavailable"
VERIFIED_MISSING = "procurement_allocation_verified_not_committed"
NOT_COMMITTED = "procurement_allocation_not_committed"
PRESERVE_TERMINAL = {"cancelled", "rejected", "expired"}


@dataclass(frozen=True)
class ReceiptCheck:
    step: PlanStep
    key: str
    item_id: str
    receipt: ToolResult


def current_subject(service, subject):
    live = service.current_subject(subject.id, subject.tenant)
    if live is None or not live.active or live != subject:
        raise ApprovalError(403, "subject_inactive")
    return live


async def live_subject(conn, service, subject):
    live = current_subject(service, subject)
    await conn.execute(
        "SELECT id FROM org_members WHERE tenant=%s AND id=%s FOR SHARE",
        (live.tenant, live.id),
    )
    await conn.execute(
        "SELECT id FROM org_departments WHERE tenant=%s ORDER BY id FOR SHARE",
        (live.tenant,),
    )
    member = await ensure_active_member(conn, live)
    if not member or member["department_id"] != live.department_id:
        raise ApprovalError(403, "procurement_allocation_read_forbidden")
    return live


async def root_view(conn, service, subject, request_id, *, can_resolve: bool = False):
    live = current_subject(service, subject)
    parent = await service.row(conn, request_id, live)
    await require_readable(conn, service, parent, live)
    if (
        parent.get("workflow_version") != 2
        or not parent["snapshot"].get("procurement")
        or parent["snapshot"].get("onboarding_p5")
    ):
        raise ApprovalError(404, "approval_not_found")
    from core.procurement.manual_closure import require_open

    await require_open(conn, live.tenant, request_id)
    await require_check_authority(service, parent, parent, live)
    view = await stages.view(service, conn, parent, live, can_resolve=can_resolve)
    scope = view.get("allocation_scope") or {}
    if scope.get("reason") == "approval_not_found":
        raise ApprovalError(404, "approval_not_found")
    if scope.get("forbidden"):
        raise ApprovalError(403, "procurement_allocation_read_forbidden")
    pending = view["procurement_result"].get("pending_verification", [])
    if not pending:
        await check_unproven_batch(conn, service, live, parent)
    live = current_subject(service, subject)
    latest = await service.row(conn, request_id, live)
    await require_readable(conn, service, latest, live)
    await require_check_authority(service, latest, latest, live)
    if latest["requester"] != parent["requester"] or latest["plan_hash"] != parent["plan_hash"]:
        raise ApprovalError(403, "procurement_allocation_read_forbidden")
    current_subject(service, subject)
    async with conn.transaction():
        await require_local_access(conn, service, parent, parent, subject)
    return view, pending


async def require_readable(conn, service, row, live):
    # Match detail's nondisclosure boundary before the policy capability check.
    if not await service._in_visibility_scope(conn, row, live):
        raise ApprovalError(404, "approval_not_found")
    await service.readable(row, live, conn=conn)


def check_actions(parent, batch, subject):
    if parent["requester"] == subject.id and batch["requester"] == subject.id:
        return ("approval.create",)
    return ("approval.reconcile", "recovery.authorize")


async def require_check_authority(service, parent, batch, live):
    ids = (batch["id"],) if parent["id"] == batch["id"] else (parent["id"], batch["id"])
    for action in check_actions(parent, batch, live):
        for request_id in ids:
            await service.require(live, action, request_id)


async def check_unproven_batch(conn, service, subject, parent):
    """Do not report no work if contradictory evidence suppresses the pending projection."""
    from core.procurement.operations import execution_steps
    from core.procurement.paid_allocation import (
        allocation_children,
        original_order,
        single_purchase,
    )
    from core.procurement.revisions import inspect_retained

    async def verify_batch(batch):
        unresolved = {
            entry["step_id"]
            for entry in await execution_steps(conn, batch)
            if entry.get("operation") == "money.bind_seat" and ambiguous(entry)
        }
        if unresolved:
            evidence = AllocationEvidence()
            await inspect_retained(conn, service, batch, allocation=True, evidence=evidence)
            if unresolved - evidence.settled:
                raise ApprovalError(503, UNAVAILABLE)

    try:
        await verify_batch(parent)
        if single_purchase(parent):
            [quote] = parent["snapshot"]["procurement"]["quotes"]
            proof, _ = await inspect_retained(conn, service, parent, allocation=True)
            order = original_order(parent, proof)
            async for batch in allocation_children(
                conn,
                service,
                subject,
                parent,
                quote["item_id"],
                order and order["order_id"],
                include_ordinary=True,
            ):
                await verify_batch(batch)
    except ApprovalError as exc:
        if exc.status != 409:
            raise
        raise ApprovalError(503, UNAVAILABLE) from exc


def with_verification(view, outcome="no_pending_verification", *, batch_id=None, steps=()):
    verification = {"outcome": outcome, "checked_steps": list(steps)}
    if batch_id is not None:
        verification["batch_request_id"] = batch_id
    return {**view, "verification": verification}


async def load_journal(conn, request_id):
    saved = await (
        await conn.execute("SELECT journal FROM execution_runs WHERE request_id=%s", (request_id,))
    ).fetchone()
    if not saved:
        raise ApprovalError(503, UNAVAILABLE)
    return saved["journal"]


def journal_outputs(journal):
    return {
        e["step_id"]: e["result"]
        for e in journal["steps"]
        if e["status"] == "succeeded" and not ambiguous(e) and e.get("result")
    }


async def lock_batch(conn, batch):
    # Same request -> gate lock order as the supplier commit guard.
    latest = await (
        await conn.execute(
            "SELECT status FROM approval_requests WHERE id=%s AND tenant=%s FOR UPDATE",
            (batch["id"], batch["tenant"]),
        )
    ).fetchone()
    await conn.execute(
        "SELECT gate_id FROM approval_gates WHERE request_id=%s ORDER BY ordinal FOR UPDATE",
        (batch["id"],),
    )
    return latest["status"]


async def require_live_access(conn, service, parent_id, batch, subject):
    live = current_subject(service, subject)
    parent = await service.row(conn, parent_id, live)
    await require_readable(conn, service, parent, live)
    latest = parent if parent_id == batch["id"] else await service.row(conn, batch["id"], live)
    if latest["requester"] != batch["requester"] or latest["plan_hash"] != batch["plan_hash"]:
        raise ApprovalError(403, "procurement_allocation_read_forbidden")
    if parent_id != batch["id"]:
        await require_readable(conn, service, latest, live)
    if latest["snapshot"].get("onboarding_p5"):
        raise ApprovalError(404, "approval_not_found")
    await require_check_authority(service, parent, latest, live)
    current_subject(service, subject)
    return parent


async def require_local_access(conn, service, authorized_parent, batch, subject):
    live = await live_subject(conn, service, subject)
    for authorized in (authorized_parent, batch):
        row = await service.row(conn, authorized["id"], live)
        if not await service._in_visibility_scope(conn, row, live):
            raise ApprovalError(404, "approval_not_found")
        if (
            row["requester"] != authorized["requester"]
            or row["plan_hash"] != authorized["plan_hash"]
        ):
            raise ApprovalError(403, "procurement_allocation_read_forbidden")
        if row["id"] == authorized_parent["id"]:
            parent = row
    current_subject(service, subject)
    return parent


async def manually_closed(conn, batch_id):
    from core.procurement.manual_closure import load_manual_closure

    request = await (
        await conn.execute("SELECT tenant FROM approval_requests WHERE id=%s", (batch_id,))
    ).fetchone()
    if request and await load_manual_closure(conn, request["tenant"], batch_id):
        return True
    return bool(
        await (
            await conn.execute(
                "SELECT 1 FROM reconciliation_resolutions WHERE request_id=%s LIMIT 1", (batch_id,)
            )
        ).fetchone()
    )


async def require_order_proof(conn, service, parent, batch, targets):
    from core.procurement.paid_allocation import original_order
    from core.procurement.revisions import inspect_retained, source_row

    context = batch["snapshot"]["procurement"]
    allocation_id = context.get("allocation_order_id")
    direct_revision = parent["id"] == batch["id"] and context.get("source_revision")
    own_paid = set()
    try:
        if direct_revision:
            visited = {parent["id"]}
            while source := parent["snapshot"]["procurement"].get("source_revision"):
                child = parent
                parent = await source_row(conn, child, source, visited)
                link = await (
                    await conn.execute(
                        "SELECT 1 FROM procurement_revisions WHERE tenant=%s "
                        "AND request_id=%s AND parent_request_id=%s",
                        (child["tenant"], child["id"], parent["id"]),
                    )
                ).fetchone()
                if not link:
                    raise ApprovalError(503, UNAVAILABLE)
                visited.add(parent["id"])
            if not allocation_id:
                batch_proof, _ = await inspect_retained(conn, service, batch, allocation=True)
                own_paid = {
                    (o["order_id"], o["item_id"])
                    for o in batch_proof["orders"]
                    if o["source_id"] == batch["id"]
                }
        proof, _ = await inspect_retained(conn, service, parent, allocation=True)
    except ApprovalError as exc:
        if exc.status != 409:
            raise
        raise ApprovalError(503, UNAVAILABLE) from exc
    if parent["id"] != batch["id"]:
        if direct_revision and not allocation_id:
            paid = {(o["order_id"], o["item_id"]) for o in proof["orders"]}
            reused = {(r["order_id"], r["item_id"]) for r in context.get("reused_licenses", [])}
            allowed = (paid & reused) | own_paid
        else:
            order = original_order(parent, proof)
            if not order or (allocation_id and order["order_id"] != allocation_id):
                raise ApprovalError(503, UNAVAILABLE)
            allowed = {(order["order_id"], order["item_id"])}
            if not allocation_id:
                allowed &= {
                    (r["order_id"], r["item_id"]) for r in context.get("reused_licenses", [])
                }
        if not set(targets).issubset(allowed):
            raise ApprovalError(503, UNAVAILABLE)
        return
    paid = {(o["order_id"], o["item_id"]) for o in proof["orders"]}
    for order_id, item_id in targets:
        if allocation_id and allocation_id != order_id:
            raise ApprovalError(503, UNAVAILABLE)
        if (order_id, item_id) in paid:
            continue
        if allocation_id or not any(
            r["order_id"] == order_id and r["item_id"] == item_id
            for r in context.get("reused_licenses", [])
        ):
            raise ApprovalError(503, UNAVAILABLE)
        active = await (
            await conn.execute(
                "SELECT state->'orders'->%s AS value FROM mockcorp_state WHERE tenant=%s",
                (order_id, batch["tenant"]),
            )
        ).fetchone()
        order = (active or {}).get("value") or {}
        if order.get("item") != item_id or refund_state(order).blocked:
            raise ApprovalError(503, UNAVAILABLE)


async def complete_job(conn, batch_id, reason=None):
    await conn.execute(
        "UPDATE background_jobs SET status='completed',last_error=%s,updated_at=now() "
        "WHERE request_id=%s",
        (reason, batch_id),
    )


async def fence(conn, service, subject, parent_id, batch):
    """Commit revocation before reading 'missing' a second time."""
    authorized_parent = await require_live_access(conn, service, parent_id, batch, subject)
    async with conn.transaction():
        status = await lock_batch(conn, batch)
        await require_local_access(conn, service, authorized_parent, batch, subject)
        if await manually_closed(conn, batch["id"]):
            raise ApprovalError(409, "reconciliation_already_closed")
        current_subject(service, subject)
        await conn.execute(
            "UPDATE approval_gates SET revoked_at=COALESCE(revoked_at,now()),status='blocked' "
            "WHERE request_id=%s AND status!='completed' "
            "AND (revoked_at IS NULL OR status!='blocked')",
            (batch["id"],),
        )
        if status not in stages.TERMINAL:
            await conn.execute(
                "UPDATE approval_requests SET status='blocked' WHERE id=%s", (batch["id"],)
            )
        await conn.execute(
            "UPDATE background_jobs SET status='blocked',last_error=%s,updated_at=now() "
            "WHERE request_id=%s AND (status!='blocked' OR last_error IS DISTINCT FROM %s)",
            (ALLOCATION_OUTCOME_UNKNOWN, batch["id"], ALLOCATION_OUTCOME_UNKNOWN),
        )
        recorded = await (
            await conn.execute(
                "SELECT 1 FROM workflow_events WHERE tenant=%s AND request_id=%s "
                "AND event_key='allocation_fence'",
                (batch["tenant"], batch["id"]),
            )
        ).fetchone()
        if not recorded:
            actor = "user:" + subject.id
            await stages.event(
                conn,
                batch,
                "allocation_fence",
                "blocked",
                actor=actor,
                details={"reason": ALLOCATION_OUTCOME_UNKNOWN},
            )
            await service.audit.append(
                conn,
                subject.tenant,
                actor,
                "procurement.allocation_fence",
                {"request_id": batch["id"], "parent_request_id": parent_id},
                request_id=batch["id"],
            )
        current_subject(service, subject)


async def read_receipt(gateway, step, key):
    try:
        receipt = await gateway.receipt(step, key)
    except (GrantError, AttributeError) as exc:
        raise ApprovalError(503, UNAVAILABLE) from exc
    if receipt.status not in {"succeeded", "missing"}:
        raise ApprovalError(503, UNAVAILABLE)
    return receipt


async def apply_receipts(conn, service, subject, parent_id, batch, plan, gate, checks):
    batch_id = batch["id"]
    outcomes = {}
    authorized_parent = await require_live_access(conn, service, parent_id, batch, subject)
    async with conn.transaction():
        # Take locks in the supplier's order: stock, approval request, then gates.
        await conn.execute(
            "SELECT tenant FROM mockcorp_state WHERE tenant=%s FOR SHARE", (batch["tenant"],)
        )
        status = await lock_batch(conn, batch)
        parent = await require_local_access(conn, service, authorized_parent, batch, subject)
        if await manually_closed(conn, batch_id):
            raise ApprovalError(409, "reconciliation_already_closed")
        journal = await load_journal(conn, batch_id)
        entries = {entry["step_id"]: entry for entry in journal["steps"]}
        outputs = journal_outputs(journal)
        try:
            targets = {
                check.step.id: binding_target(batch, check.step, outputs) for check in checks
            }
        except ApprovalError as exc:
            raise ApprovalError(503, UNAVAILABLE) from exc
        await require_order_proof(conn, service, parent, batch, targets.values())
        current_subject(service, subject)
        try:
            await persist_effects(conn, batch, journal)
        except ApprovalError as exc:
            if exc.status != 409:
                raise
            raise ApprovalError(503, UNAVAILABLE) from exc
        existing = await allocation_checks(conn, batch)
        gates = await stages.gates(conn, batch_id)
        write_gate = next(g for g in gates if g["gate_id"] == gate["gate_id"])
        delivered_seats = {
            sid: ev["summary"].get("seat_id")
            for sid, ev in existing.items()
            if ev["status"] == VERIFIED_DELIVERED and isinstance(ev["summary"].get("seat_id"), str)
        }
        for check in checks:
            step, key = check.step, check.key
            order_id, item_id = targets[step.id]
            entry = entries.get(step.id, {})
            if (
                item_id != check.item_id
                or step.id in existing
                or not ambiguous(entry)
                or entry.get("key") != key
            ):
                raise ApprovalError(503, UNAVAILABLE)
            delivered = check.receipt.status == "succeeded"
            try:
                value = await step_result(
                    conn, batch, step, entry, outputs, True, pending=True, missing=not delivered
                )
                if delivered:
                    if not value or value["id"] != check.receipt.result_id:
                        raise ApprovalError(503, UNAVAILABLE)
                    effect = await current_effect(conn, batch, step.operation, value, key)
                    if effect["order_id"] != order_id or effect["item_id"] != check.item_id:
                        raise ApprovalError(503, UNAVAILABLE)
                elif not write_gate["revoked_at"] or status not in stages.TERMINAL:
                    raise ApprovalError(503, UNAVAILABLE)
            except ApprovalError as exc:
                if exc.status != 409:
                    raise
                raise ApprovalError(503, UNAVAILABLE) from exc
            outcome = VERIFIED_DELIVERED if delivered else VERIFIED_NOT_COMMITTED
            outcomes[step.id] = outcome
            if delivered:
                delivered_seats[step.id] = value["id"]
            await stages.event(
                conn,
                batch,
                f"allocation_check:{step.id}",
                outcome,
                gate_id=gate["gate_id"],
                step_id=step.id,
                actor="user:" + subject.id,
                details={
                    "step_id": step.id,
                    "receipt_key": key,
                    "order_id": order_id,
                    "item_id": check.item_id,
                    "verified_by": subject.id,
                    **({"seat_id": value["id"]} if delivered else {}),
                },
            )
        all_delivered = set(delivered_seats)
        next_gate = next((g for g in gates if g["ordinal"] == gate["ordinal"] + 1), None)
        complete = not next_gate and all(
            step.id in all_delivered
            or (
                entries.get(step.id, {}).get("status") == "succeeded"
                and not ambiguous(entries[step.id])
            )
            for step in plan.steps
        )
        if complete:
            from core.procurement.revisions import inspect_retained

            # Every retained effect must still be proven after recording the new checks.
            # A failed earlier seat must not turn this independently valid check into completion.
            try:
                proof, issue = await inspect_retained(conn, service, batch, allocation=True)
                keys = {s["receipt_key"] for s in proof["seats"] if s["source_id"] == batch_id}
                complete = not issue and all(
                    entries.get(step.id, {}).get("key") in keys
                    for step in plan.steps
                    if step.operation == "money.bind_seat"
                )
            except ApprovalError as exc:
                if exc.status != 409:
                    raise
                complete = False
        if complete and status not in PRESERVE_TERMINAL:
            # Count checked deliveries in a temporary projection, never in the saved journal.
            delivery_journal = {
                **journal,
                "steps": [
                    {**entry, "status": "succeeded", "result": {"id": delivered_seats[sid]}}
                    if sid in all_delivered
                    else entry
                    for sid, entry in entries.items()
                ],
            }
            delivered = (
                summary(batch, delivery_journal, settled=all_delivered)["status"] == "delivered"
            )
            await conn.execute(
                "UPDATE approval_gates SET status='completed' WHERE request_id=%s AND gate_id=%s",
                (batch_id, gate["gate_id"]),
            )
            if delivered:
                await conn.execute(
                    "UPDATE approval_requests SET status='succeeded',current_gate=NULL WHERE id=%s",
                    (batch_id,),
                )
                await stages.event(
                    conn, batch, "completed", "succeeded", actor="user:" + subject.id
                )
            else:
                reason = "procurement_purchased_unassigned_requester_finance_followup"
                await conn.execute(
                    "UPDATE approval_requests SET status='blocked' WHERE id=%s", (batch_id,)
                )
                await stages.event(
                    conn,
                    batch,
                    "stop:blocked:" + reason,
                    "blocked",
                    gate_id=gate["gate_id"],
                    reason=reason,
                    actor="user:" + subject.id,
                )
        elif status not in stages.TERMINAL:
            await conn.execute(
                "UPDATE approval_requests SET status='blocked' WHERE id=%s", (batch_id,)
            )
            await conn.execute(
                "UPDATE approval_gates SET status='blocked' WHERE request_id=%s AND gate_id=%s "
                "AND status!='completed'",
                (batch_id, gate["gate_id"]),
            )
        await complete_job(
            conn,
            batch_id,
            VERIFIED_MISSING if VERIFIED_NOT_COMMITTED in outcomes.values() else None,
        )
        outcome = (
            VERIFIED_DELIVERED
            if VERIFIED_DELIVERED in outcomes.values()
            else VERIFIED_NOT_COMMITTED
        )
        await service.audit.append(
            conn,
            subject.tenant,
            "user:" + subject.id,
            "procurement.allocation_check",
            {
                "request_id": batch_id,
                "outcome": outcome,
                "checked_steps": [check.step.id for check in checks],
            },
            request_id=batch_id,
        )
        current_subject(service, subject)
    return outcome


def pending_batches(pending):
    groups = {}
    for target in pending:
        groups.setdefault(target["batch_request_id"], []).append(target)
    return groups


async def can_check_pending(conn, service, parent, subject, pending) -> bool:
    """Project the action on readable pending batches, outside row-lock transactions."""
    if (
        parent.get("workflow_version") != 2
        or not parent["snapshot"].get("procurement")
        or parent["snapshot"].get("onboarding_p5")
        or not pending
    ):
        return False
    for action in check_actions(parent, parent, subject):
        if not await service.permitted(subject, action, parent["id"]):
            return False
    for batch_id, targets in pending_batches(pending).items():
        batch = await service.row(conn, batch_id, subject)
        if await manually_closed(conn, batch_id):
            continue
        existing = await allocation_checks(conn, batch)
        if all(p["step_id"] in existing for p in targets):
            continue
        for action in check_actions(parent, batch, subject):
            if not await service.permitted(subject, action, batch_id):
                return False
        return True
    return False


async def next_batch(conn, service, subject, pending):
    all_closed = True
    for batch_id, targets in pending_batches(pending).items():
        batch = await service.row(conn, batch_id, subject)
        if await manually_closed(conn, batch_id):
            continue
        all_closed = False
        existing = await allocation_checks(conn, batch)
        if any(p["step_id"] not in existing for p in targets):
            return batch_id
    if all_closed:
        raise ApprovalError(409, "reconciliation_already_closed")
    raise ApprovalError(503, UNAVAILABLE)


async def verify(service, subject, request_id, gateway):
    can_resolve = await service.permitted(subject, "approval.resolve")
    async with service.connection() as conn:
        view, pending = await root_view(conn, service, subject, request_id, can_resolve=can_resolve)
        if not pending:
            return with_verification(view)
        batch_id = await next_batch(conn, service, subject, pending)
    async with service.session(batch_id, wait_for_lock=True) as (conn, _graph):
        # Another checker may have settled these same steps while we waited for the worker lock.
        view, pending = await root_view(conn, service, subject, request_id, can_resolve=can_resolve)
        if not pending:
            return with_verification(view)
        targets = [p for p in pending if p["batch_request_id"] == batch_id]
        if not targets:
            raise ApprovalError(503, UNAVAILABLE)
        live = current_subject(service, subject)
        batch = await service.row(conn, batch_id, live)
        authorized_parent = await require_live_access(conn, service, request_id, batch, subject)
        async with conn.transaction():
            parent = await require_local_access(conn, service, authorized_parent, batch, subject)
            if await manually_closed(conn, batch_id):
                raise ApprovalError(409, "reconciliation_already_closed")
            existing = await allocation_checks(conn, batch)
            targets = [p for p in targets if p["step_id"] not in existing]
            if not targets:
                raise ApprovalError(503, UNAVAILABLE)
            await require_order_proof(
                conn, service, parent, batch, {(p["order_id"], p["item_id"]) for p in targets}
            )
        try:
            plan = service.cipher.open(batch["execution_payload"], batch["tenant"], batch_id)
            journal = await load_journal(conn, batch_id)
            steps = {step.id: step for step in plan.steps}
            entries = {entry["step_id"]: entry for entry in journal["steps"]}
            ids = {p["step_id"] for p in targets}
            [gate] = [
                g
                for g in await stages.gates(conn, batch_id)
                if g["credential"] and ids <= g["contract"]["steps"].keys()
            ]
            grant = ConstrainedExecutionGrant.model_validate_json(
                service.cipher.fernet.decrypt(gate["credential"].encode())
            )
            gateway.bind(grant, plan, journal)
            steps_to_check = [
                (steps[p["step_id"]], entries[p["step_id"]]["key"], p["item_id"]) for p in targets
            ]
        except (InvalidToken, KeyError, TypeError, ValueError) as exc:
            raise ApprovalError(503, UNAVAILABLE) from exc
        checks = [
            ReceiptCheck(step, key, item_id, await read_receipt(gateway, step, key))
            for step, key, item_id in steps_to_check
        ]
        if any(check.receipt.status == "missing" for check in checks):
            await fence(conn, service, subject, request_id, batch)
            checks = [
                replace(check, receipt=await read_receipt(gateway, check.step, check.key))
                if check.receipt.status == "missing"
                else check
                for check in checks
            ]
        outcome = await apply_receipts(
            conn, service, subject, request_id, batch, plan, gate, checks
        )
        view, _ = await root_view(conn, service, subject, request_id, can_resolve=can_resolve)
        return with_verification(
            view, outcome, batch_id=batch_id, steps=[check.step.id for check in checks]
        )
