"""Review and project receipt-backed batches on one original supplier order."""

from core.errors import ApprovalError
from core.graph.stages import TERMINAL
from core.procurement import intake
from core.procurement.receipt_evidence import CONTRADICTION, inspect_effects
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


async def batches(conn, service, subject, original, proof, *, lock=False):
    """Follow only explicit allocation successors; carry verified evidence forward once."""
    [order] = proof["orders"]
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
        context = child["snapshot"]["procurement"]
        inherited = context.get("source_revision") or {}
        if (
            context.get("allocation_order_id") != order["order_id"]
            or context["quotes"]
            or context["total_cents"] != 0
            or {r["order_id"] for r in context["reused_licenses"]} != {order["order_id"]}
            or inherited.get("parent_id") != current["id"]
            or inherited.get("parent_plan_hash") != current["plan_hash"]
            or child["requester"] != original["requester"]
        ):
            raise ApprovalError(409, "procurement_revision_already_replaced")
        proof, reason = await inspect_effects(conn, service, child, proof, allocation=True)
        if proof["orders"] != [order]:
            raise ApprovalError(409, UNIQUE_ORDER)
        yield child, proof, reason
        current = child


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


def collect_deliveries(source, proof, order, seen_people: set[str], deliveries=None):
    """Attribute only this request's verified receipts, using its frozen assignments."""
    assignments = source["snapshot"]["procurement"].get("assignments", {}).get(order["item_id"], [])
    people = {p["identity_user_id"]: p["person_id"] for p in assignments}
    for seat in proof["seats"]:
        if (seat["source_id"], seat["order_id"], seat["item_id"]) != (
            source["id"], order["order_id"], order["item_id"],
        ):
            continue
        person = people.get(seat["identity_user_id"])
        if not person or person in seen_people:
            raise ApprovalError(409, CONTRADICTION)
        seen_people.add(person)
        if deliveries is not None:
            deliveries[seat["seat_id"]] = {
                "seat_id": seat["seat_id"], "receipt_key": seat["receipt_key"], "person_id": person,
            }


async def eligible_batch(conn, service, parent, subject, body, *, lock=False):
    """Shared workspace review. A new command holds the original and locks each successor."""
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


async def project_batches(conn, service, subject, original, proof, result, unavailable_reason):
    context = original["snapshot"]["procurement"]
    batch_order = context.get("allocation_order_id")
    if not batch_order and not single_purchase(original):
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
    inherited = [s for s in proof.get("seats", []) if order and batch_order
                 and s["order_id"] == order["order_id"] and s["item_id"] == order["item_id"]
                 and s["source_id"] != original["id"]]
    forbidden = False
    try:
        if inherited:
            # A child detail includes its predecessors but never its successors. Attribute those
            # seats using the same frozen source snapshots already checked by inspect_retained.
            parents = {s["source_id"] for s in inherited}
            prior = await (await conn.execute(
                "SELECT id,snapshot FROM approval_requests WHERE tenant=%s AND id=ANY(%s) "
                "ORDER BY created_at,id", (original["tenant"], list(parents)),
            )).fetchall()
            if len(prior) != len(parents):
                raise ApprovalError(409, CONTRADICTION)
            for row in prior:
                collect_deliveries(row, proof, order, seen_people, verified)
        if order:
            collect_deliveries(original, proof, order, seen_people, verified)
            if not batch_order:
                async for source, evidence, reason in batches(
                    conn, service, subject, original, proof
                ):
                    unavailable_reason = unavailable_reason or reason
                    collect_deliveries(source, evidence, order, seen_people, verified)
    except ApprovalError as exc:
        if exc.status not in {403, 404, 409}:
            raise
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
    if unavailable_reason:
        if unavailable_reason not in {UNIQUE_ORDER, "procurement_revision_already_replaced"}:
            result["status"] = "needs_reconciliation"
        scope = {"available": False, "reason": unavailable_reason}
        if forbidden:
            scope["forbidden"] = True
        return scope
    if not order or batch_order:
        return None
    result["pending_seats"] = result["expected_seats"] - len(seen_people)
    if seen_people:
        result["status"] = "partially_delivered" if result["pending_seats"] else "delivered"
    if source["status"] not in TERMINAL:
        return {"available": False, "reason": IN_PROGRESS}
    if result["pending_seats"]:
        try:
            await intake.reusable_license(
                conn, original["tenant"], context["department_id"], order["order_id"],
                order["item_id"], 1,
            )
        except ApprovalError as exc:
            if exc.status != 409:
                raise
            return {"available": False, "reason": exc.detail}
        return {"available": True, "order_id": order["order_id"], "item_id": order["item_id"]}
    return None
