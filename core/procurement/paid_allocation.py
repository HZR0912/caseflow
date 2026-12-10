"""Review and project receipt-backed batches on one original supplier order."""

from core.errors import ApprovalError
from core.graph.contracts import Ref
from core.graph.stages import TERMINAL
from core.procurement import intake
from core.procurement.receipt_evidence import (
    CHANGED,
    CONTRADICTION,
    VERIFIED_DELIVERED,
    VERIFIED_NOT_COMMITTED,
    AllocationEvidence,
    allocation_checks,
    inspect_effects,
    quote_items,
)
from core.procurement.revisions import approval_amount, payment_proof, retained
from core.tools.preview_auth import digest

UNIQUE_ORDER = "procurement_allocation_unique_order_required"
IN_PROGRESS = "procurement_allocation_batch_in_progress"


def single_purchase(row):
    context = row["snapshot"]["procurement"]
    return (
        len(context["quotes"]) == 1
        and not context.get("reused_licenses")
        and not context.get("source_revision")
        and not context.get("onboarding_person_ids")
        and not row["snapshot"].get("onboarding_p5")
    )


def original_order(row, proof):
    orders = proof.get("orders", [])
    if single_purchase(row) and len(orders) == 1 and orders[0]["source_id"] == row["id"]:
        return orders[0]
    return None


async def retryable_ordinary(conn, service, child, order_id, item_id, *, checks=None):
    from core.procurement.revisions import inspect_retained

    context = child["snapshot"]["procurement"]
    if (
        not order_id
        or context.get("quotes") != []
        or context.get("total_cents") != 0
        or {(r["order_id"], r["item_id"]) for r in context.get("reused_licenses", [])}
        != {(order_id, item_id)}
        or child["status"] not in TERMINAL
    ):
        return False
    evidence = AllocationEvidence()
    _, reason = await inspect_retained(conn, service, child, allocation=True, evidence=evidence)
    if checks is None:
        checks = await allocation_checks(conn, child)
    return not reason and any(
        sid in evidence.settled and check["status"] == VERIFIED_NOT_COMMITTED
        for sid, check in checks.items()
    )


async def allocation_children(
    conn, service, subject, original, item_id, order_id=None, *, lock=False, include_ordinary=False
):
    """Follow readable frozen links, even when the root receipt cannot prove its order."""
    current = original
    visited = {current["id"]}
    while True:
        children = await (
            await conn.execute(
                "SELECT a.* FROM procurement_revisions r JOIN approval_requests a "
                "ON a.tenant=r.tenant AND a.id=r.request_id WHERE r.tenant=%s "
                "AND r.parent_request_id=%s AND r.reason='requester_confirmed_new_quote_and_plan'"
                + (" FOR UPDATE OF a" if lock else ""),
                (original["tenant"], current["id"]),
            )
        ).fetchall()
        if not children:
            return
        if len(children) != 1:
            raise ApprovalError(409, "procurement_revision_already_replaced")
        child = children[0]
        await service.readable(child, subject, conn=conn)
        if child["id"] in visited:
            raise ApprovalError(409, "procurement_revision_source_invalid")
        visited.add(child["id"])
        context = child["snapshot"].get("procurement") or {}
        inherited = context.get("source_revision") or {}
        child_order = context.get("allocation_order_id")
        ordinary = not child_order
        if ordinary:
            if not include_ordinary and not await retryable_ordinary(
                conn, service, child, order_id, item_id
            ):
                if not order_id:
                    return
                raise ApprovalError(409, "procurement_revision_already_replaced")
            reused = {
                r["order_id"]
                for r in context.get("reused_licenses", [])
                if r["item_id"] == item_id and (not order_id or r["order_id"] == order_id)
            }
            if len(reused) != 1:
                raise ApprovalError(409, "procurement_revision_already_replaced")
            child_order = next(iter(reused))
        if (
            child["snapshot"].get("onboarding_p5")
            or (order_id and child_order != order_id)
            or (
                not ordinary
                and (
                    context.get("quotes") != []
                    or context.get("total_cents") != 0
                    or {(r["order_id"], r["item_id"]) for r in context["reused_licenses"]}
                    != {(child_order, item_id)}
                )
            )
            or inherited.get("parent_id") != current["id"]
            or inherited.get("parent_plan_hash") != current["plan_hash"]
            or child["requester"] != original["requester"]
        ):
            raise ApprovalError(409, "procurement_revision_already_replaced")
        order_id = child_order
        yield child
        current = child


async def batches(
    conn, service, subject, original, proof, *, lock=False, pending_by_batch=None, anomalies=None
):
    """Fold receipt evidence; absent root order proof permits pending projection only."""
    order = original_order(original, proof)
    item_id = original["snapshot"]["procurement"]["quotes"][0]["item_id"]
    async for child in allocation_children(
        conn,
        service,
        subject,
        original,
        item_id,
        order and order["order_id"],
        lock=lock,
        include_ordinary=pending_by_batch is not None,
    ):
        pending = AllocationEvidence(anomalies=anomalies if anomalies is not None else set())
        proof, reason = await inspect_effects(
            conn,
            service,
            child,
            proof or None,
            allocation=True,
            evidence=pending if pending_by_batch is not None else None,
        )
        if order and order not in proof["orders"]:
            raise ApprovalError(409, UNIQUE_ORDER)
        if pending_by_batch is None and order and proof["orders"] != [order]:
            raise ApprovalError(409, UNIQUE_ORDER)
        if pending_by_batch is not None and pending.pending_bindings:
            pending_by_batch[child["id"]] = pending.pending_bindings
        yield child, proof, reason


def review_binding(context, *, live_threshold, live_version):
    # Do not bind unrelated batches or the previous free count. Eligibility rechecks both.
    return digest(
        {
            "order": context.allocation_order_id,
            "department": context.department_id,
            "purpose": context.purpose,
            "assignments": context.assignments,
            "valid_until": [license.get("valid_until") for license in context.reused_licenses],
            "amount": context.approval_total_cents,
            "payable": context.total_cents,
            "finance": context.high_amount,
            "threshold": context.threshold_cents,
            "policy": context.policy_version,
            "live_threshold": live_threshold,
            "live_policy": live_version,
        }
    )


def collect_deliveries(
    source, proof, order, seen_people: set[str], deliveries=None, *, strict=True
):
    """Attribute only this request's verified receipts, using its frozen assignments."""
    for seat in proof.get("seats", []):
        if (seat["source_id"], seat["order_id"], seat["item_id"]) != (
            source["id"],
            order["order_id"],
            order["item_id"],
        ):
            continue
        person = intake.binding_recipient(
            source["snapshot"], order["item_id"], seat["identity_user_id"]
        )
        if not person or person in seen_people:
            if strict:
                raise ApprovalError(409, CONTRADICTION)
            continue
        seen_people.add(person)
        if deliveries is not None:
            deliveries[seat["seat_id"]] = {
                "seat_id": seat["seat_id"],
                "receipt_key": seat["receipt_key"],
                "person_id": person,
            }


async def eligible_batch(conn, service, parent, subject, body, *, lock=False):
    """Shared workspace review. A new command holds the original and locks each successor."""
    from core.procurement.manual_closure import require_open

    await require_open(conn, parent["tenant"], parent["id"])
    proof = await retained(conn, service, parent, allocation=single_purchase(parent))
    order = original_order(parent, proof)
    if not order or order["order_id"] != body.allocation_order_id:
        raise ApprovalError(409, UNIQUE_ORDER)
    if body.payment_proof is not None and body.payment_proof != payment_proof(parent, proof):
        raise ApprovalError(409, "procurement_payment_changed")
    if (
        len(body.lines) != 1
        or body.expected_total_cents != 0
        or body.onboarding_person_ids
        or body.lines[0].reuse_order_id != order["order_id"]
        or body.lines[0].item_id != order["item_id"]
        or body.lines[0].quote is not None
        or body.lines[0].reuse_allocations is not None
    ):
        raise ApprovalError(409, "procurement_allocation_original_license_required")
    line = body.lines[0]
    if body.assignee_ids or len(line.assignee_ids) != line.quantity:
        raise ApprovalError(422, "procurement_assignee_quantity_invalid")
    department = parent["snapshot"]["procurement"]["department_id"]
    if body.department_id not in (None, department):
        raise ApprovalError(403, "procurement_department_forbidden")
    source = parent
    delivered_people: set[str] = set()
    collect_deliveries(parent, proof, order, delivered_people)
    async for child, evidence, reason in batches(conn, service, subject, parent, proof, lock=lock):
        if reason:
            raise ApprovalError(409, reason)
        collect_deliveries(child, evidence, order, delivered_people)
        source, proof = child, evidence
    if source["status"] not in TERMINAL:
        raise ApprovalError(409, IN_PROGRESS)
    # Only the verified reuse line reaches intake; the supplier quote path is unreachable.
    facts = body.facts_for_storage().model_copy(update={"department_id": department})
    _, context = await intake.resolve(
        service,
        subject,
        facts,
        source_revision=proof,
        new_assignees_only=True,
        excluded_people=delivered_people,
        client=None,
        base_url="",
        bearer="",
        connection=conn,
    )
    original = parent["snapshot"]["procurement"]
    amount = max(approval_amount(original), proof["paid_cents"])
    # A finance contract can also come from a stricter execution-time policy recheck.
    finance = await (
        await conn.execute(
            "SELECT contract->'candidate_scope' AS rule FROM approval_gates "
            "WHERE request_id=ANY(%s) AND gate_id='finance' ORDER BY (request_id=%s) DESC LIMIT 1",
            ([parent["id"], source["id"]], parent["id"]),
        )
    ).fetchone()
    rule = finance["rule"] if finance else original if original["high_amount"] else None
    live_threshold, live_version = context.threshold_cents, context.policy_version
    threshold, version = (
        (rule["threshold_cents"], rule["policy_version"])
        if rule
        else (live_threshold, live_version)
    )
    if rule and threshold > amount:
        raise ApprovalError(409, "procurement_revision_source_invalid")
    context = context.model_copy(
        update={
            "allocation_order_id": order["order_id"],
            "approval_total_cents": amount,
            "threshold_cents": threshold,
            "policy_version": version,
            "high_amount": amount >= threshold,
        }
    )
    binding = review_binding(context, live_threshold=live_threshold, live_version=live_version)
    if body.allocation_review is not None and body.allocation_review != binding:
        raise ApprovalError(409, "procurement_allocation_review_changed")
    return source, context, binding


async def recipient_names(conn, subject, recipients):
    if not recipients:
        return []
    _, names = await intake.directory_people(
        conn, subject, person_ids=[p["person_id"] for p in recipients]
    )
    display = {row["id"]: row["display_name"] for row in names}
    return [dict(p, display_name=display.get(p["person_id"]) or p["person_id"]) for p in recipients]


async def verification_history(conn, subject, batch, checks):
    if not checks:
        return []
    steps = {s["id"]: s for s in batch["snapshot"]["plan"]["steps"]}
    results = []
    for sid, check in checks.items():
        step = steps.get(sid, {})
        summary = check["summary"]
        if step.get("operation") != "money.bind_seat" or check["status"] not in {
            VERIFIED_DELIVERED,
            VERIFIED_NOT_COMMITTED,
        }:
            continue
        item_id, order_id = summary.get("item_id"), summary.get("order_id")
        person = intake.binding_recipient(
            batch["snapshot"], item_id, step["arguments"].get("user_id")
        )
        if person and order_id:
            results.append(
                dict(
                    person_id=person,
                    batch_request_id=batch["id"],
                    step_id=sid,
                    item_id=item_id,
                    order_id=order_id,
                    outcome=check["status"],
                )
            )
    return await recipient_names(conn, subject, sorted(results, key=lambda p: p["step_id"]))


async def pending_recipients(conn, subject, batch, order, bindings, seen_people):
    people = set(seen_people)
    pending = []
    quotes = dict(quote_items(batch["snapshot"]["procurement"]))
    for step, _receipt in bindings:
        ref = step.arguments.get("order_id")
        if isinstance(ref, Ref):
            if (
                order["order_id"] is not None
                or ref.field != "id"
                or quotes.get(ref.step) != order["item_id"]
                or order.get("quote_step", ref.step) != ref.step
            ):
                continue
        elif not isinstance(ref, str) or ref != order["order_id"]:
            continue
        person = intake.binding_recipient(
            batch["snapshot"], order["item_id"], step.arguments.get("user_id")
        )
        if not person or person in people:
            continue
        people.add(person)
        pending.append(
            dict(
                person_id=person,
                batch_request_id=batch["id"],
                step_id=step.id,
                item_id=order["item_id"],
                order_id=order["order_id"],
            )
        )
    return await recipient_names(conn, subject, pending)


async def project_batches(
    conn, service, subject, original, proof, result, unavailable_reason, *, evidence
):
    from core.procurement.delivery import seat_aftercare_projection

    try:
        scope = await _project_batches(
            conn, service, subject, original, proof, result, unavailable_reason, evidence=evidence
        )
    except ApprovalError as exc:
        if exc.status != 409 or exc.detail != CONTRADICTION:
            raise
        result.update(status="needs_reconciliation", pending_seats=0)
        scope = {"available": False, "reason": CONTRADICTION}
    if not original["snapshot"].get("onboarding_p5"):
        columns = await seat_aftercare_projection(conn, service, subject, original)
        columns["allocatable_remaining"] = await allocatable_remaining(
            conn,
            service,
            subject,
            original,
            proof,
            scope,
            unavailable_reason=unavailable_reason,
            holders=columns["current_holders"],
        )
        result.update(columns)
    return scope


async def allocatable_remaining(
    conn, service, subject, original, proof, scope, *, unavailable_reason, holders
):
    from core.procurement.manual_closure import require_open
    from core.procurement.operations import authorize_parent

    def unavailable(reason):
        return {"quantity": None, "reason": reason}

    context = original["snapshot"]["procurement"]
    order = original_order(original, proof)
    if original["requester"] != subject.id or original["tenant"] != subject.tenant:
        return unavailable("procurement_revision_requester_required")
    if any(holder["status"] == "unverified" for holder in holders):
        return unavailable(CHANGED)
    if unavailable_reason or not order:
        return unavailable(unavailable_reason or UNIQUE_ORDER)
    if scope and not scope["available"]:
        return unavailable(scope["reason"])
    if original["status"] not in TERMINAL:
        return unavailable(IN_PROGRESS)
    try:
        await service.require(subject, "approval.create")
        await authorize_parent(service, conn, original, subject, "revise", allocating=True)
        await require_open(conn, subject.tenant, original["id"])
        member, managed = await intake.candidate_scope(conn, subject)
        department = context["department_id"]
        if not member or (department != member["department_id"] and department not in managed):
            return unavailable("procurement_department_forbidden")
        license = await intake.reusable_license(
            conn,
            subject.tenant,
            department,
            order["order_id"],
            order["item_id"],
            0,
            service=service,
            subject=subject,
        )
    except ApprovalError as exc:
        if exc.status not in {403, 404, 409, 503}:
            raise
        return unavailable(exc.detail)
    occupied = sum(holder["order_id"] == order["order_id"] for holder in holders)
    return {
        "quantity": max(0, min(license["available"], order["quantity"] - occupied)),
        "reason": None,
    }


async def _project_batches(
    conn,
    service,
    subject,
    original,
    proof,
    result,
    unavailable_reason,
    *,
    evidence: AllocationEvidence,
):
    histories = await verification_history(
        conn, subject, original, await allocation_checks(conn, original)
    )
    if histories:
        result["allocation_verifications"] = histories
    bindings = evidence.pending_bindings
    settled = evidence.settled
    context = original["snapshot"]["procurement"]
    batch_order = context.get("allocation_order_id")
    if bindings and unavailable_reason == CHANGED and single_purchase(original):
        from core.procurement.operations import journal

        # A refund invalidates allocation capacity, but not independently settled binds.
        try:
            await journal(conn, original, service=service)
        except ApprovalError as exc:
            if exc.status != 409:
                raise
        else:
            bindings = []
            result["unknown_steps"] = []
    if not batch_order and not single_purchase(original):
        if bindings or settled:
            targets = {
                o["order_id"]: o
                for o in (*context.get("reused_licenses", []), *proof.get("orders", []))
            }
            pending = []
            deliveries = {}
            retained_seats = [s for s in proof.get("seats", []) if s["source_id"] != original["id"]]
            for target in targets.values():
                seen = set()
                collect_deliveries(original, proof, target, seen, deliveries, strict=False)
                pending.extend(
                    await pending_recipients(conn, subject, original, target, bindings, seen)
                )
            # Match missing order proof against the frozen purchase step, not a guessed SKU.
            mapped = {p["step_id"] for p in pending}
            quotes = dict(quote_items(context))
            frozen_steps = {s["id"]: s for s in original["snapshot"]["plan"]["steps"]}
            for binding in bindings:
                step, _ = binding
                if step.id in mapped:
                    continue
                frozen_ref = frozen_steps.get(step.id, {}).get("arguments", {}).get("order_id")
                if not isinstance(frozen_ref, dict) or frozen_ref.get("field") != "id":
                    continue
                item_id = quotes.get(frozen_ref.get("step"))
                ref = step.arguments.get("order_id")
                if item_id and (not isinstance(ref, str) or ref not in targets):
                    target = {"item_id": item_id, "order_id": ref if isinstance(ref, str) else None}
                    pending.extend(
                        await pending_recipients(conn, subject, original, target, [binding], set())
                    )
                    unavailable_reason = unavailable_reason or UNIQUE_ORDER
            delivered_count = len(deliveries) + len(retained_seats)
            result.update(
                delivered_seats=delivered_count,
                retained_seats=retained_seats,
                seat_ids=list(deliveries),
                deliveries=list(deliveries.values()),
            )
            if pending:
                result.update(
                    status="needs_reconciliation",
                    pending_verification=pending,
                    pending_verification_seats=len(pending),
                )
            elif delivered_count == result["expected_seats"]:
                result["status"] = "delivered"
            elif delivered_count:
                result["status"] = "partially_delivered"
            if unavailable_reason:
                return {"available": False, "reason": unavailable_reason}
            if pending:
                return {
                    "available": False,
                    "reason": UNIQUE_ORDER
                    if (not context.get("source_revision") and targets)
                    else CONTRADICTION,
                }
        if not context.get("source_revision") and (
            proof.get("orders") or context.get("reused_licenses")
        ):
            return {"available": False, "reason": UNIQUE_ORDER}
        return None
    order = (
        next((o for o in proof.get("orders", []) if o["order_id"] == batch_order), None)
        if batch_order
        else original_order(original, proof)
    )
    source = original
    seen_people: set[str] = set()
    verified = {}
    inherited = [
        s
        for s in proof.get("seats", [])
        if order
        and batch_order
        and s["order_id"] == order["order_id"]
        and s["item_id"] == order["item_id"]
        and s["source_id"] != original["id"]
    ]
    forbidden = False
    replaced = False
    pending = []
    pending_people = set()
    anomalies = set(evidence.anomalies)

    async def add_pending(source, target, source_bindings):
        mapped = await pending_recipients(
            conn, subject, source, target, source_bindings, seen_people | pending_people
        )
        if len(mapped) != len(source_bindings) or any(
            value is not None and value["item"] != target["item_id"] for _, value in source_bindings
        ):
            anomalies.add(CONTRADICTION)
        pending.extend(mapped)
        pending_people.update(p["person_id"] for p in mapped)

    def collect(source, evidence):
        nonlocal unavailable_reason
        try:
            collect_deliveries(source, evidence, order, seen_people, verified)
        except ApprovalError as exc:
            if exc.status != 409:
                raise
            anomalies.add(exc.detail)
            unavailable_reason = unavailable_reason or exc.detail

    try:
        if inherited:
            # A child detail includes its predecessors but never its successors. Attribute those
            # seats using the same frozen source snapshots already checked by inspect_retained.
            parents = {s["source_id"] for s in inherited}
            prior = await (
                await conn.execute(
                    "SELECT id,snapshot FROM approval_requests WHERE tenant=%s AND id=ANY(%s) "
                    "ORDER BY created_at,id",
                    (original["tenant"], list(parents)),
                )
            ).fetchall()
            if len(prior) != len(parents):
                raise ApprovalError(409, CONTRADICTION)
            for row in prior:
                collect_deliveries(row, proof, order, seen_people, verified)
        if order:
            collect(original, proof)
        if bindings:
            target = order or next(
                (r for r in context.get("reused_licenses", []) if r["order_id"] == batch_order),
                None,
            )
            if target:
                await add_pending(original, target, bindings)
            elif not batch_order:
                # Payment proof is missing: preserve frozen recipient attribution only.
                # This fallback must never qualify an order for further allocation.
                order_ids = {
                    ref if isinstance(ref, str) else None
                    for step, _ in bindings
                    for ref in [step.arguments.get("order_id")]
                }
                if len(order_ids) > 1:
                    anomalies.add(CONTRADICTION)
                unavailable_reason = unavailable_reason or UNIQUE_ORDER
                for order_id in sorted(order_ids, key=lambda value: value or ""):
                    target = {"item_id": context["quotes"][0]["item_id"], "order_id": order_id}
                    group = [
                        binding
                        for binding in bindings
                        if binding[0].arguments.get("order_id") == order_id
                        or (
                            order_id is None
                            and isinstance(binding[0].arguments.get("order_id"), Ref)
                        )
                    ]
                    await add_pending(original, target, group)
        if not batch_order:
            pending_by_batch = {}
            async for source, batch_proof, reason in batches(
                conn,
                service,
                subject,
                original,
                proof,
                pending_by_batch=pending_by_batch,
                anomalies=anomalies,
            ):
                checks = await allocation_checks(conn, source)
                histories.extend(await verification_history(conn, subject, source, checks))
                if histories:
                    result["allocation_verifications"] = histories
                bindings = pending_by_batch.pop(source["id"], ())
                child_context = source["snapshot"]["procurement"]
                ordinary_replacement = not child_context.get("allocation_order_id")
                if ordinary_replacement and not replaced:
                    replaced = not await retryable_ordinary(
                        conn,
                        service,
                        source,
                        order and order["order_id"],
                        context["quotes"][0]["item_id"],
                        checks=checks,
                    )
                target = order or next(
                    (
                        r
                        for r in child_context.get("reused_licenses", [])
                        if r["item_id"] == context["quotes"][0]["item_id"]
                    ),
                    None,
                )
                if not order:
                    unavailable_reason = unavailable_reason or UNIQUE_ORDER
                elif not ordinary_replacement:
                    collect(source, batch_proof)
                else:
                    # A retryable ordinary revision still does not confer allocation provenance.
                    verified_seats = {
                        check["summary"].get("seat_id")
                        for check in checks.values()
                        if check["status"] == VERIFIED_DELIVERED
                    }
                    collect(
                        source,
                        {
                            "seats": [
                                seat
                                for seat in batch_proof["seats"]
                                if seat["seat_id"] in verified_seats
                            ]
                        },
                    )
                if bindings and target:
                    await add_pending(source, target, bindings)
                unavailable_reason = unavailable_reason or reason
    except ApprovalError as exc:
        if exc.status not in {403, 404, 409}:
            raise
        anomalies.add(exc.detail)
        unavailable_reason, forbidden = exc.detail, exc.status == 403

    retained_seats = [s for s in inherited if s["seat_id"] in verified]
    result["delivered_seats"] = len(verified)
    for seat in retained_seats:
        del verified[seat["seat_id"]]
    # Keep journal step IDs for this row; never project a delivery from its journal alone.
    journal = {d["receipt_key"]: d for d in result["deliveries"]}
    result["deliveries"] = [{**journal.get(d["receipt_key"], {}), **d} for d in verified.values()]
    result["seat_ids"] = list(verified)
    if batch_order:
        result.update(retained_seats=retained_seats, retained_orders=[order] if order else [])
    if replaced and unavailable_reason != "approval_not_found" and not forbidden:
        unavailable_reason = "procurement_revision_already_replaced"
        if pending:
            result["status"] = "needs_reconciliation"
    if unavailable_reason:
        if unavailable_reason not in {UNIQUE_ORDER, "procurement_revision_already_replaced"}:
            result["status"] = "needs_reconciliation"
        if pending:
            result.update(pending_verification=pending, pending_verification_seats=len(pending))
            remaining = result["expected_seats"] - len(seen_people) - len(pending)
            if (
                order
                and unavailable_reason in {CONTRADICTION, "procurement_revision_already_replaced"}
                and not anomalies
                and remaining >= 0
            ):
                order_id, tenant = order["order_id"], original["tenant"]
                usage = await intake.license_usage(conn, tenant, [order_id])
                free = intake.free_license_seats(order["quantity"], usage[order_id])
                if 0 <= free <= remaining:
                    # External reuse can consume capacity without appearing in the batch history.
                    unproven = await (
                        await conn.execute(
                            "SELECT 1 FROM mockcorp_state s, jsonb_each(s.state->'seats') seat "
                            "WHERE s.tenant=%s AND seat.value->>'order_id'=%s "
                            "AND seat.value->'active'='true' AND NOT EXISTS ("
                            "SELECT 1 FROM mockcorp_receipts r WHERE r.tenant=s.tenant "
                            "AND r.status_code=201 AND r.response->>'operation'='money.bind_seat' "
                            "AND r.response->'result'->>'id'=seat.key "
                            "AND r.response->'result'->>'order_id'=%s "
                            "AND r.response->'result'->>'user_id'=seat.value->>'user_id'"
                            ") LIMIT 1",
                            (tenant, order_id, order_id),
                        )
                    ).fetchone()
                    if not unproven:
                        result["pending_seats"] = free
        if (
            unavailable_reason == "procurement_revision_already_replaced"
            and not pending
            and not anomalies
            and not result.get("unknown_steps")
            and order
            and seen_people
        ):
            remaining = result["expected_seats"] - len(seen_people)
            if remaining == 0:
                result.update(status="delivered", pending_seats=0)
            elif remaining > 0:
                usage = (await intake.license_usage(conn, original["tenant"], [order["order_id"]]))[
                    order["order_id"]
                ]
                free = intake.free_license_seats(order["quantity"], usage)
                result.update(status="partially_delivered", pending_seats=min(remaining, free))
        scope = {"available": False, "reason": unavailable_reason}
        if forbidden:
            scope["forbidden"] = True
        return scope
    if batch_order and not unavailable_reason and not result["unknown_steps"]:
        if len(verified) + len(retained_seats) == result["expected_seats"]:
            result["status"] = "delivered"
        elif verified or retained_seats:
            result["status"] = "partially_delivered"
    if not order or batch_order:
        return None
    remaining = result["expected_seats"] - len(seen_people)
    usage = (await intake.license_usage(conn, original["tenant"], [order["order_id"]]))[
        order["order_id"]
    ]
    free = intake.free_license_seats(order["quantity"], usage)
    result["pending_seats"] = min(remaining, free)
    if seen_people:
        result["status"] = "partially_delivered" if remaining else "delivered"
    if source["status"] not in TERMINAL:
        return {"available": False, "reason": IN_PROGRESS}
    if remaining > 0 and not result["pending_seats"]:
        return {"available": False, "reason": "procurement_reuse_license_capacity_changed"}
    if result["pending_seats"]:
        try:
            await intake.reusable_license(
                conn,
                original["tenant"],
                context["department_id"],
                order["order_id"],
                order["item_id"],
                1,
                service=service,
                subject=subject,
            )
        except ApprovalError as exc:
            if exc.status != 409:
                raise
            return {"available": False, "reason": exc.detail}
        return {"available": True, "order_id": order["order_id"], "item_id": order["item_id"]}
    return None
