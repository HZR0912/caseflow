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
            or (
                getattr(body, "allocation_order_id", None) is None
                and existing["parent_request_id"] != parent_id
            )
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


async def settled_allocation_proof(conn, service, parent, unknown):
    from core.procurement.receipt_evidence import AllocationEvidence
    from core.procurement.revisions import inspect_retained
    from core.tools.execution import is_allocation_bind

    if service is None or not all(is_allocation_bind(parent, e.get("operation")) for e in unknown):
        return None
    evidence = AllocationEvidence()
    proof, issue = await inspect_retained(conn, service, parent, allocation=True, evidence=evidence)
    if not issue and all(entry["step_id"] in evidence.settled for entry in unknown):
        return proof
    return None


def allocation_steps(service, batch):
    if digest(batch["snapshot"]) != batch["plan_hash"]:
        return {}
    plan = service.cipher.open(batch["execution_payload"], batch["tenant"], batch["id"])
    if digest(plan.model_dump(mode="json", exclude_unset=True)) != batch["snapshot"].get(
        "execution_plan_hash"
    ):
        return {}
    return {step.id: step for step in plan.steps}


async def unknown_binds_settled(conn, service, batch, unknown) -> bool:
    """Check bind settlement from local evidence, independently of the refund balance."""
    from core.procurement.allocation_verification import journal_outputs
    from core.procurement.receipt_evidence import allocation_checks, checked_effect

    steps = allocation_steps(service, batch)
    if not steps:
        return False
    outputs = journal_outputs({"steps": await execution_steps(conn, batch)})
    checks = await allocation_checks(conn, batch)
    for entry in unknown:
        step = steps.get(entry["step_id"])
        check = checks.get(entry["step_id"])
        if (
            entry.get("operation") != "money.bind_seat"
            or step is None
            or step.operation != "money.bind_seat"
            or check is None
        ):
            return False
        try:
            await checked_effect(conn, batch, step, entry, outputs, check)
        except ApprovalError as exc:
            if exc.status != 409:
                raise
            return False
    return True


async def journal(conn, parent, *, service=None):
    from core.procurement.allocation_verification import journal_outputs
    from core.procurement.receipt_evidence import CONTRADICTION, ambiguous, step_result

    entries = await execution_steps(conn, parent)
    unknown = [entry for entry in entries if ambiguous(entry)]
    if not unknown:
        return entries
    if service is not None:
        steps = allocation_steps(service, parent)
        outputs = journal_outputs({"steps": entries})
        orders = set()
        for entry in entries:
            if entry["operation"] != "money.create_order" or entry["status"] != "succeeded":
                continue
            step = steps.get(entry["step_id"])
            if step is None or step.operation != "money.create_order":
                raise ApprovalError(409, CONTRADICTION)
            try:
                payment = await step_result(conn, parent, step, entry, outputs, True)
                saved = await refunds.original(conn, parent["tenant"], payment["id"])
            except ApprovalError as exc:
                if exc.status != 409:
                    raise
                raise ApprovalError(409, CONTRADICTION) from exc
            # The original payment must still match; only its refund balance may change.
            if saved["key"] != entry["key"] or any(
                saved["value"].get(field) != payment[field]
                for field in ("id", "item", "total_cents", "quantity", "currency")
            ):
                raise ApprovalError(409, CONTRADICTION)
            orders.add(payment["id"])
        reused = {
            r["order_id"] for r in parent["snapshot"]["procurement"].get("reused_licenses", [])
        }
        if (
            len(orders) == 1
            and len(orders | reused) == 1
            and await unknown_binds_settled(conn, service, parent, unknown)
        ):
            return entries
    raise ApprovalError(409, CONTRADICTION)


async def revision_paid_items(conn, service, parent):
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
    entries = await execution_steps(conn, parent)
    context = parent["snapshot"]["procurement"]
    reused = context.get("reused_licenses", [])
    inherited = (context.get("source_revision") or {}).get("orders", [])
    paid_orders = {p["order_id"] for p in (*reused, *inherited)}
    paid = {p["item_id"]: p["order_id"] for p in (*reused, *inherited)}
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
            paid_orders.add(result["id"])
    from core.procurement.receipt_evidence import ambiguous

    unknown = [entry for entry in entries if ambiguous(entry)]
    if not unknown:
        return paid
    if len(paid_orders) == 1:
        proof = await settled_allocation_proof(conn, service, parent, unknown)
        if proof is not None:
            if {o["order_id"] for o in proof["orders"]} == paid_orders:
                return paid
            # Standalone reuse has no payment in the parent chain to include in the proof.
            if (
                not proof["orders"]
                and not context.get("source_revision")
                and {r["order_id"] for r in reused} == paid_orders
            ):
                for license in reused:
                    order_id, item_id = license["order_id"], license["item_id"]
                    active = await (
                        await conn.execute(
                            "SELECT state->'orders'->%s AS value FROM mockcorp_state "
                            "WHERE tenant=%s AND state->'orders'->%s->>'id'=%s "
                            "AND state->'orders'->%s->>'item'=%s",
                            (order_id, parent["tenant"], order_id, order_id, order_id, item_id),
                        )
                    ).fetchone()
                    from core.procurement.seat_capacity import refund_state

                    if not active or refund_state(active["value"]).blocked:
                        break
                else:
                    return paid
    raise ApprovalError(409, "procurement_existing_effects_require_original_reconciliation")


async def revision_source_eligible(conn, service, parent):
    from core.procurement.manual_closure import require_open

    await require_open(conn, parent["tenant"], parent["id"])
    """Prove the retained effects and capacity of a revision source."""
    from core.procurement.revisions import retained
    from core.procurement.seat_capacity import refund_state

    paid = await revision_paid_items(conn, service, parent)
    proof = await retained(conn, service, parent)
    capacities = {o["order_id"]: o["quantity"] for o in proof["orders"]}
    for reused in parent["snapshot"]["procurement"].get("reused_licenses", []):
        order_id = reused["order_id"]
        if order_id not in capacities:
            row = await (
                await conn.execute(
                    "SELECT state->'orders'->%s AS license FROM mockcorp_state WHERE tenant=%s",
                    (order_id, parent["tenant"]),
                )
            ).fetchone()
            license = (row or {}).get("license") or {}
            if (
                license.get("id") != order_id
                or license.get("item") != reused["item_id"]
                or refund_state(license).blocked
            ):
                raise ApprovalError(409, "procurement_retained_effect_changed")
            capacities[order_id] = license["quantity"]
    return paid, proof, capacities


async def revision_target_eligibility(conn, service, parent, targets):
    paid, proof, capacities = await revision_source_eligible(conn, service, parent)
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


async def ensure_no_pending_order_allocations(conn, service, tenant, order_id):
    from core.procurement import intake
    from core.procurement.receipt_evidence import CONTRADICTION, ambiguous

    usage = (await intake.license_usage(conn, tenant, [order_id])).get(order_id)
    if usage and (usage["reserved"] or usage["reserved_people"]):
        raise ApprovalError(409, CONTRADICTION)
    batches = await (
        await conn.execute(
            "SELECT a.* FROM approval_requests a WHERE a.tenant=%s "
            "AND a.snapshot->'procurement'->>'allocation_order_id'=%s",
            (tenant, order_id),
        )
    ).fetchall()
    for batch in batches:
        unknown = [
            entry
            for entry in await execution_steps(conn, batch)
            if entry.get("operation") == "money.bind_seat" and ambiguous(entry)
        ]
        if unknown and not await unknown_binds_settled(conn, service, batch, unknown):
            raise ApprovalError(409, CONTRADICTION)


async def verified_refundable_order(conn, service, tenant, order_id, payment_key):
    await ensure_no_pending_order_allocations(conn, service, tenant, order_id)
    saved = await refunds.original(conn, tenant, order_id)
    receipt = saved["response"]["result"]
    order = saved["value"]
    if (
        saved["key"] != payment_key
        or not isinstance(order, dict)
        or not (order.get("id") == receipt.get("id") == order_id)
        or not (order.get("currency") == receipt.get("currency") == "CNY")
        or any(
            field not in receipt or field not in order or order[field] != receipt[field]
            for field in ("item", "quantity", "total_cents")
        )
    ):
        raise ApprovalError(409, "procurement_original_payment_changed")
    return saved


async def verify_refund_pending_allocations(conn, service, row):
    """Recheck the order for new refunds, including under the supplier's state lock."""
    proof = row["snapshot"]["procurement"]["refund"]
    if proof.get("policy") in {"seat_refund_b1", "seat_refund_b2"}:
        await refunds.verify(conn, row)
        from core.procurement.seat_refund_reviews import _one

        case = await _one(
            conn,
            "SELECT status FROM procurement_seat_refund_cases WHERE tenant=%s "
            "AND refund_request_id=%s",
            (row["tenant"], row["id"]),
        )
        if case["status"] != "refunded":
            await verified_refundable_order(
                conn, service, row["tenant"], proof["order_id"], proof["payment_receipt_key"]
            )
        return
    for entry in await execution_steps(conn, row):
        if entry["operation"] == "money.refund" and entry["status"] == "succeeded":
            receipt = await (
                await conn.execute(
                    "SELECT response FROM mockcorp_receipts WHERE tenant=%s AND key=%s AND "
                    "status_code=201",
                    (row["tenant"], entry["key"]),
                )
            ).fetchone()
            result = (receipt or {}).get("response", {}).get("result", {})
            if (
                result.get("id") == entry["result"]["id"]
                and result.get("order_id") == proof["order_id"]
                and result.get("amount_cents") == proof["amount_cents"]
            ):
                return
    await verified_refundable_order(
        conn, service, row["tenant"], proof["order_id"], proof["payment_receipt_key"]
    )
    from core.procurement.seat_capacity import refund_claims

    if (await refund_claims(conn, row["tenant"], [proof["order_id"]]))[proof["order_id"]]:
        raise ApprovalError(409, "seat_refund_claim_changed")


async def prepare_refund(service, conn, parent, subject, body, result_id):
    entries = await journal(conn, parent, service=service)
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
    saved = await verified_refundable_order(
        conn, service, subject.tenant, body.order_id, payment["key"]
    )
    from core.procurement.seat_capacity import refund_claims

    if (await refund_claims(conn, subject.tenant, [body.order_id]))[body.order_id]:
        raise ApprovalError(409, "seat_refund_claim_changed")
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
            and person.id not in {subject.id, parent["requester"]}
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
            if new_revision:
                from core.procurement.manual_closure import require_open

                await require_open(conn, subject.tenant, parent["id"])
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
            service,
            conn,
            graph,
            subject,
            request_id,
            review_id,
            newly_committed=created or (review_id is not None and not prior),
        )


async def _committed_result(
    service,
    conn,
    graph,
    subject,
    request_id,
    review_id,
    *,
    newly_committed,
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
