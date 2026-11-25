"""Atomic business commands around the existing approval persistence and stage engine."""

import json
from uuid import NAMESPACE_URL, uuid5

from core.errors import ApprovalError
from core.graph import stages
from core.graph.approval_service import digest
from core.memory.organization import ensure_active_member
from core.procurement import refunds
from core.tools.payload import PreparedApproval


def operation_id(subject, key):
    return str(
        uuid5(
            NAMESPACE_URL, json.dumps(["procurement-operation-v1", subject.tenant, subject.id, key])
        )
    )


def confirmation_hash(body):
    # A server default date may change between retries. Explicit confirmation fields
    # (including an explicitly supplied date) always remain bound.
    return digest(body.model_dump(mode="json", exclude_unset=True))


def operation_hash(body, addressed_parent):
    confirmation = confirmation_hash(body)
    if getattr(body, "allocation_order_id", None) is not None:
        # The stored predecessor advances for each batch. Bind the caller's stable URL as well.
        return digest({"allocation_root": addressed_parent, "confirmation": confirmation})
    return confirmation


async def authorize_parent(
    service, conn, parent, subject, kind, *, allocating=False, correction_id=None
):
    await service.readable(parent, subject, conn=conn)
    context = parent["snapshot"].get("procurement")
    if not context:
        raise ApprovalError(403, "procurement_parent_required")
    if kind == "revise":
        if parent["requester"] != subject.id:
            raise ApprovalError(403, "procurement_revision_requester_required")
        if context.get("refund") or parent["snapshot"].get("onboarding_p5"):
            raise ApprovalError(409, "procurement_revision_standalone_required")
        if allocating and correction_id is not None:
            raise ApprovalError(409, "procurement_allocation_standalone_required")
    elif parent["requester"] != subject.id and not (
        subject.has_role("finance") and await service.permitted(subject, "money.read_ledger")
    ):
        raise ApprovalError(403, "procurement_refund_requester_or_finance_required")


async def record(
    conn, subject, key, kind, parent_id, body, *, request_id=None, review_id=None, addressed_id=None
):
    await conn.execute(
        "INSERT INTO procurement_operations(id,tenant,requester,business_key,kind,"
        "parent_request_id,input_hash,result_request_id,manual_review_id) "
        "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            operation_id(subject, key),
            subject.tenant,
            subject.id,
            key,
            kind,
            parent_id,
            operation_hash(body, addressed_id or parent_id),
            request_id,
            review_id,
        ),
    )


async def replay(conn, subject, key, kind, parent_id, body):
    existing = await (
        await conn.execute(
            "SELECT * FROM procurement_operations WHERE tenant=%s AND requester=%s "
            "AND business_key=%s",
            (subject.tenant, subject.id, key),
        )
    ).fetchone()
    if existing:
        if (
            existing["kind"] != kind
            or existing["input_hash"] != operation_hash(body, parent_id)
            or (getattr(body, "allocation_order_id", None) is None
                and existing["parent_request_id"] != parent_id)
        ):
            raise ApprovalError(409, "procurement_operation_key_conflict")
        return existing["result_request_id"], existing["manual_review_id"]

    # Adopt only proven old operations. Ordinary create's key space cannot become a
    # revision, and an old relationship is never reconstructed from matching money.
    legacy_id = str(uuid5(NAMESPACE_URL, json.dumps([subject.tenant, subject.id, key])))
    legacy = await (
        await conn.execute(
            "SELECT a.*,r.parent_request_id,r.reason AS relation_reason FROM approval_requests a "
            "LEFT JOIN procurement_revisions r ON r.request_id=a.id WHERE a.id=%s AND a.tenant=%s",
            (legacy_id, subject.tenant),
        )
    ).fetchone()
    if legacy:
        expected_reason = (
            "refund_for_original_payment"
            if kind == "refund"
            else "requester_confirmed_new_quote_and_plan"
        )
        legacy_body = body
        if "today" not in body.model_fields_set:
            legacy_body = body.model_copy(
                update={"today": legacy["created_at"].astimezone().date()}
            )
        if (
            legacy["parent_request_id"] != parent_id
            or legacy["relation_reason"] != expected_reason
            or legacy["input_hash"] != digest(legacy_body.model_dump(mode="json"))
            or legacy_id == parent_id
        ):
            raise ApprovalError(409, "procurement_operation_key_conflict")
        await record(conn, subject, key, kind, parent_id, body, request_id=legacy_id)
        return legacy_id, None
    review_id = str(uuid5(NAMESPACE_URL, repr([subject.tenant, subject.id, key])))
    legacy_review = await (
        await conn.execute(
            "SELECT * FROM procurement_manual_reviews WHERE id=%s AND tenant=%s",
            (review_id, subject.tenant),
        )
    ).fetchone()
    if legacy_review:
        if kind != "refund" or (
            legacy_review["request_id"],
            legacy_review["requester"],
            legacy_review["order_id"],
            legacy_review["amount_cents"],
            legacy_review["business_reason"],
        ) != (parent_id, subject.id, body.order_id, body.amount_cents, body.reason):
            raise ApprovalError(409, "procurement_operation_key_conflict")
        allowed = {"order_id", "amount_cents", "reason"}
        if body.model_fields_set - allowed:
            raise ApprovalError(409, "procurement_legacy_operation_binding_unproven")
        await record(conn, subject, key, kind, parent_id, body, review_id=review_id)
        return None, review_id
    return None


async def execution_steps(conn, parent):
    saved = await (
        await conn.execute(
            "SELECT journal FROM execution_runs WHERE request_id=%s", (parent["id"],)
        )
    ).fetchone()
    return (saved or {}).get("journal", {}).get("steps", [])


async def journal(conn, parent):
    entries = await execution_steps(conn, parent)
    if any(e.get("outcome_unknown") or e.get("status") == "running" for e in entries):
        raise ApprovalError(409, "procurement_existing_effects_require_original_reconciliation")
    return entries


async def revision_paid_items(conn, parent):
    """Reject replaced or unreconciled sources before preparing any revision."""
    successor = await (
        await conn.execute(
            "SELECT request_id FROM procurement_revisions WHERE tenant=%s AND parent_request_id=%s "
            "AND reason='requester_confirmed_new_quote_and_plan' LIMIT 1",
            (parent["tenant"], parent["id"]),
        )
    ).fetchone()
    if successor:
        raise ApprovalError(409, "procurement_revision_already_replaced")
    entries = await journal(conn, parent)
    paid = {
        p["item_id"]: p["order_id"]
        for p in parent["snapshot"]["procurement"].get("reused_licenses", [])
    }
    paid.update(
        {
            p["item_id"]: p["order_id"]
            for p in (parent["snapshot"]["procurement"].get("source_revision") or {}).get(
                "orders", []
            )
        }
    )
    for entry in entries:
        if entry["operation"] != "money.create_order":
            continue
        if not entry.get("key"):
            if entry.get("attempts") or entry["status"] == "succeeded":
                raise ApprovalError(409, "procurement_order_receipt_unproven")
            # A stopped multi-line plan includes untouched later steps. They have
            # no execution key or receipt yet and are not paid orders.
            continue
        receipt = await (
            await conn.execute(
                "SELECT response FROM mockcorp_receipts WHERE tenant=%s AND key=%s "
                "AND status_code=201",
                (parent["tenant"], entry["key"]),
            )
        ).fetchone()
        if receipt and entry["status"] != "succeeded":
            raise ApprovalError(409, "procurement_existing_effects_require_original_reconciliation")
        if entry["status"] == "succeeded":
            result = (receipt or {}).get("response", {}).get("result", {})
            if not result or result.get("id") != entry["result"]["id"]:
                raise ApprovalError(409, "procurement_order_receipt_unproven")
            paid[result["item"]] = result["id"]
    return paid


async def revision_target_eligibility(conn, service, parent, targets):
    from core.procurement.revisions import retained

    paid = await revision_paid_items(conn, parent)
    proof = await retained(conn, service, parent)
    capacities = {o["order_id"]: o["quantity"] for o in proof["orders"]}
    for reused in parent["snapshot"]["procurement"].get("reused_licenses", []):
        order_id = reused["order_id"]
        if order_id not in capacities:
            row = await (await conn.execute(
                "SELECT state->'orders'->%s AS license FROM mockcorp_state WHERE tenant=%s",
                (order_id, parent["tenant"]),
            )).fetchone()
            license = (row or {}).get("license") or {}
            if (license.get("id") != order_id or license.get("item") != reused["item_id"]
                    or license.get("refunded_cents")):
                raise ApprovalError(409, "procurement_retained_effect_changed")
            capacities[order_id] = license["quantity"]
    totals = {}
    for item_id, quantity in targets:
        totals[item_id] = totals.get(item_id, 0) + quantity
    for item_id, quantity in totals.items():
        if item_id in paid and quantity > capacities[paid[item_id]]:
            raise ApprovalError(409, "procurement_revision_target_exceeds_paid_license")
    return paid, proof


async def validate_revision(conn, service, parent, body):
    from core.procurement.revisions import payment_proof

    paid, proof = await revision_target_eligibility(
        conn, service, parent, ((line.item_id, line.quantity) for line in body.lines)
    )
    if body.payment_proof is not None and body.payment_proof != payment_proof(parent, proof):
        raise ApprovalError(409, "procurement_payment_changed")
    for line in body.lines:
        if line.item_id in paid and line.reuse_order_id != paid[line.item_id]:
            raise ApprovalError(409, "procurement_paid_item_requires_original_license_reuse")
    if body.payment_proof is None:
        required = {order["order_id"] for order in proof["orders"]} | set(paid.values())
        required.update(
            line["order_id"]
            for line in parent["snapshot"]["procurement"].get("reused_licenses", [])
        )
        if not required.issubset({line.reuse_order_id for line in body.lines}):
            raise ApprovalError(409, "procurement_payment_changed")
    return proof


async def prepare_refund(service, conn, parent, subject, body, result_id):
    entries = await journal(conn, parent)
    payment = next(
        (
            e
            for e in entries
            if e["operation"] == "money.create_order"
            and e["status"] == "succeeded"
            and e["result"]["id"] == body.order_id
        ),
        None,
    )
    if not payment:
        raise ApprovalError(409, "procurement_order_not_in_original_request")
    saved = await refunds.original(conn, subject.tenant, body.order_id)
    if saved["key"] != payment["key"]:
        raise ApprovalError(409, "procurement_original_payment_changed")
    reason = refunds.eligibility(saved, body.amount_cents)
    if not reason:
        snapshot, plan = await refunds.prepare(
            conn,
            subject.tenant,
            subject.id,
            parent["snapshot"]["procurement"]["department_id"],
            body,
            saved,
        )
        return PreparedApproval(snapshot, plan)
    owner = None
    for candidate in service.approvers_provider() if service.approvers_provider else []:
        person = service.current_subject(candidate["id"], subject.tenant)
        if (
            person
            and person.id != subject.id
            and person.has_role("finance")
            and "procurement.approve_high_amount" in person.capabilities
            and (person.approval_limit_cents or 0) >= body.amount_cents
            and await ensure_active_member(conn, person)
        ):
            try:
                await service.readable(parent, person, conn=conn)
            except ApprovalError:
                continue
            owner = person.id
            break
    if not owner:
        raise ApprovalError(409, "procurement_refund_manual_finance_owner_required")
    await conn.execute(
        "INSERT INTO procurement_manual_reviews(id,tenant,request_id,order_id,amount_cents,"
        "requester,owner_id,reason,business_reason) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            result_id,
            subject.tenant,
            parent["id"],
            body.order_id,
            body.amount_cents,
            subject.id,
            owner,
            reason,
            body.reason,
        ),
    )
    await service.audit.append(
        conn,
        subject.tenant,
        "user:" + subject.id,
        "procurement.refund_manual_review",
        {"review_id": result_id, "owner_id": owner, "reason": reason},
        request_id=parent["id"],
    )
    return None


async def link(conn, parent, result_id, kind, subject):
    await conn.execute(
        "INSERT INTO procurement_revisions(tenant,parent_request_id,request_id,reason) "
        "VALUES(%s,%s,%s,%s)",
        (
            subject.tenant,
            parent["id"],
            result_id,
            "requester_confirmed_new_quote_and_plan"
            if kind == "revise"
            else "refund_for_original_payment",
        ),
    )
    await stages.event(
        conn,
        {"tenant": subject.tenant, "id": result_id},
        kind + "_link",
        "awaiting_approval",
        parent_request_id=parent["id"],
        actor=subject.id,
    )


async def execute(
    service, subject, parent_id, key, kind, body, *, prepare=None, correction_id=None
):
    await service.require(subject, "approval.create")
    if key.startswith("p7o:"):
        raise ApprovalError(409, "creation_key_reserved")
    result_id = operation_id(subject, key)
    created = False
    addressed_id = parent_id
    async with service.session(parent_id) as (conn, graph):
        async with conn.transaction():
            # Claim the business key before waiting for the parent, so recovery sees the writer.
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                ("procurement-operation:" + result_id,),
            )
            parent = await (
                await conn.execute(
                    "SELECT * FROM approval_requests WHERE id=%s AND tenant=%s FOR UPDATE",
                    (parent_id, subject.tenant),
                )
            ).fetchone()
            if not parent:
                raise ApprovalError(404, "approval_not_found")
            allocating = kind == "revise" and getattr(body, "allocation_order_id", None) is not None
            await authorize_parent(
                service,
                conn,
                parent,
                subject,
                kind,
                allocating=allocating,
                correction_id=correction_id,
            )
            prior = await replay(conn, subject, key, kind, parent_id, body)
            if prior:
                relation = await (
                    await conn.execute(
                        "SELECT id FROM workspace_corrections WHERE tenant=%s AND result_id=%s",
                        (subject.tenant, prior[0] or prior[1]),
                    )
                ).fetchone()
                if correction_id != (relation["id"] if relation else None):
                    raise ApprovalError(409, "correction_operation_conflict")
            revision_scope = None
            allocation = None
            new_revision = kind == "revise" and not prior
            if new_revision and allocating:
                from core.procurement.paid_allocation import eligible_batch

                parent, allocation, _ = await eligible_batch(
                    conn, service, parent, subject, body, lock=True
                )
                parent_id = parent["id"]
            elif new_revision:
                revision_scope = await validate_revision(conn, service, parent, body)
            if correction_id:
                from core.graph.corrections import bind_submission

                if kind not in {"refund", "revise"}:
                    raise ApprovalError(409, "correction_business_mismatch")
                correction = await bind_submission(
                    conn,
                    service,
                    subject,
                    correction_id,
                    "approval",
                    "refund" if kind == "refund" else "procurement",
                    result_id,
                    confirmation_hash(body),
                    validated_procurement_source=parent_id if kind == "revise" else None,
                )
                source = await service.row(conn, correction["source_id"], subject)
                await service.readable(source, subject, conn=conn)
                proof = source["snapshot"].get("procurement", {}).get("refund", {})
                relation = await (
                    await conn.execute(
                        "SELECT 1 FROM procurement_revisions WHERE tenant=%s AND "
                        "parent_request_id=%s AND request_id=%s "
                        "AND reason='refund_for_original_payment'",
                        (subject.tenant, parent_id, source["id"]),
                    )
                ).fetchone()
                if kind == "revise" and source["id"] != parent_id:
                    raise ApprovalError(409, "correction_procurement_source_mismatch")
                if kind == "refund" and (not relation or proof.get("order_id") != body.order_id):
                    raise ApprovalError(409, "correction_refund_source_mismatch")
            if prior:
                request_id, review_id = prior
            else:
                if allocation is not None:
                    from core.procurement import intake

                    prepared = PreparedApproval(
                        intake.snapshot_for(allocation), intake.plan_for(allocation)
                    )
                elif kind == "revise":
                    prepared = await prepare(revision_scope)
                else:
                    prepared = await prepare_refund(service, conn, parent, subject, body, result_id)
                request_id, review_id = (result_id, None) if prepared else (None, result_id)
                if prepared:
                    async with service.locked_session(conn, request_id):
                        await service.persist_prepared(
                            conn,
                            body,
                            subject,
                            "p7o:" + result_id.replace("-", ""),
                            prepared,
                            request_id,
                            digest(body.model_dump(mode="json")),
                        )
                    if kind == "revise":
                        if parent["status"] not in stages.TERMINAL:
                            await stages.stop(
                                conn, parent, "cancelled", "procurement_superseded_by_revision"
                            )
                        await conn.execute(
                            "UPDATE approval_gates SET revoked_at=COALESCE(revoked_at,now()) "
                            "WHERE request_id=%s AND status!='completed'",
                            (parent_id,),
                        )
                    await link(conn, parent, request_id, kind, subject)
                    created = True
                await record(
                    conn,
                    subject,
                    key,
                    kind,
                    parent_id,
                    body,
                    request_id=request_id,
                    review_id=review_id,
                    addressed_id=addressed_id,
                )
                if correction_id:
                    from core.graph.corrections import complete_submission

                    await complete_submission(
                        conn, service, subject, correction_id, result_id, confirmation_hash(body)
                    )
                await service.audit.append(
                    conn,
                    subject.tenant,
                    "user:" + subject.id,
                    "procurement." + kind,
                    {
                        "operation_id": result_id,
                        "parent_request_id": parent_id,
                        "result_request_id": request_id,
                        "manual_review_id": review_id,
                        "input_hash": confirmation_hash(body),
                    },
                    request_id=parent_id,
                )
        return await _committed_result(
            service, conn, graph, subject, request_id, review_id,
            newly_committed=created or (review_id is not None and not prior),
        )


async def _committed_result(
    service, conn, graph, subject, request_id, review_id, *, newly_committed,
):
    try:
        if review_id:
            review = await (
                await conn.execute(
                    "SELECT * FROM procurement_manual_reviews WHERE id=%s", (review_id,)
                )
            ).fetchone()
            return {**review, "next_action": "finance_verify_contract_and_supplier_proration"}
        row = await service.row(conn, request_id, subject)
        await service.readable(row, subject, conn=conn)
        result = (
            await service.drive(conn, graph, row)
            if newly_committed
            else await stages.view(service, conn, row, subject)
        )
        return {**result, "request_id": request_id}
    except ApprovalError as exc:
        if newly_committed:
            raise ApprovalError(503, "procurement_operation_committed_result_unavailable") from exc
        raise
