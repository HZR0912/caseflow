"""One P5 person request, one aggregated procurement demand and the same P7 gates."""

import httpx
from core.errors import ApprovalError
from core.graph.contracts import Plan, Ref
from core.procurement import policy, supplier
from core.procurement.intake import ProcurementContext, ProcurementRequest, plan_for


async def demand_facts(service, conn, tenant, request_id, person_id):
    """Read the original aggregate approval and prove every prepaid order by receipt."""
    from datetime import UTC, datetime

    from core.graph import stages

    parent = await (
        await conn.execute(
            "SELECT * FROM approval_requests WHERE tenant=%s AND id=%s FOR SHARE",
            (tenant, request_id),
        )
    ).fetchone()
    procurement = ((parent or {}).get("snapshot") or {}).get("procurement") or {}
    if (
        not parent
        or person_id not in procurement.get("onboarding_person_ids", [])
        or parent["status"] in {"cancelled", "rejected", "expired"}
        or parent["expires_at"] <= datetime.now(UTC)
    ):
        raise ApprovalError(409, "procurement_onboarding_demand_inactive")
    stages.check_plan(parent)
    parent_gates = await stages.gates(conn, request_id)
    await conn.execute(
        "SELECT gate_id FROM approval_gates WHERE request_id=%s FOR SHARE", (request_id,)
    )
    for gate in parent_gates:
        decision = gate["decision"] or {}
        signer = service.current_subject(decision.get("actor"), tenant)
        if (
            gate["status"] != "completed"
            or gate["revoked_at"]
            or not signer
            or decision.get("decision") != "approve"
        ):
            raise ApprovalError(403, "procurement_required_approval_inactive")
        await stages.require_gate(service, conn, parent, gate, signer, replay=True)
    saved = await (
        await conn.execute(
            "SELECT journal FROM execution_runs WHERE request_id=%s",
            (request_id,),
        )
    ).fetchone()
    entries = {e["step_id"]: e for e in (saved["journal"]["steps"] if saved else [])}
    orders = []
    for index, quote in enumerate(procurement.get("quotes", []), 1):
        entry = entries.get(f"order_{index}", {})
        if entry.get("status") != "succeeded" or entry.get("outcome_unknown"):
            raise ApprovalError(409, "procurement_demand_payment_unproven")
        receipt = await (
            await conn.execute(
                "SELECT response FROM mockcorp_receipts WHERE tenant=%s AND key=%s "
                "AND status_code=201",
                (tenant, entry["key"]),
            )
        ).fetchone()
        paid = (receipt or {}).get("response", {}).get("result", {})
        if (
            paid.get("id") != entry["result"]["id"]
            or paid.get("item") != quote["item_id"]
            or paid.get("quantity") != quote["quantity"]
            or paid.get("quote") != quote["quote"]
            or paid.get("total_cents") != quote["total_cents"]
        ):
            raise ApprovalError(409, "procurement_demand_payment_unproven")
        orders.append(
            {
                "item_id": quote["item_id"],
                "order_id": entry["result"]["id"],
                "quantity": 1,
                "receipt_key": entry["key"],
            }
        )
    if not orders:
        raise ApprovalError(409, "procurement_demand_payment_unproven")
    return parent, orders


async def verify_demand(service, conn, row):
    context = row["snapshot"]["procurement"]
    source = context["source_demand"]
    target = row["snapshot"]["onboarding_p5"]["hr_records"][0]["person_id"]
    parent, orders = await demand_facts(service, conn, row["tenant"], source["request_id"], target)
    if (
        source["plan_hash"] != parent["plan_hash"]
        or source["total_cents"] != parent["snapshot"]["procurement"]["total_cents"]
        or (
            orders != context["reused_licenses"]
            if context.get("approval_total_cents") is None
            else any(license not in orders for license in context["reused_licenses"])
        )
    ):
        raise ApprovalError(409, "procurement_demand_binding_changed")


async def attach_demand(service, subject, request, context):
    from core.graph.contracts import PlanStep, StrictModel
    from pydantic import Field

    class DemandReference(StrictModel):
        demand_request_id: str = Field(min_length=1, max_length=100)

    reference = DemandReference.model_validate(request.procurement)
    if len(request.target_person_ids) != 1:
        raise ApprovalError(422, "onboarding_single_person_required")
    async with service.connection() as conn:
        parent, orders = await demand_facts(
            service, conn, subject.tenant, reference.demand_request_id, request.target_person_ids[0]
        )
        threshold, version = await policy.current_threshold(conn, subject.tenant)
    original = parent["snapshot"]["procurement"]
    if original["department_id"] != context["department_id"]:
        raise ApprovalError(403, "procurement_department_forbidden")
    procurement = ProcurementContext(
        department_id=context["department_id"],
        requester_id=subject.id,
        total_cents=original["total_cents"],
        threshold_cents=threshold,
        policy_version=version,
        high_amount=original["total_cents"] >= threshold,
        purpose=original["purpose"],
        quotes=[],
        assignee_ids=request.target_person_ids,
        reused_licenses=orders,
        source_demand={
            "request_id": parent["id"],
            "plan_hash": parent["plan_hash"],
            "total_cents": original["total_cents"],
        },
    )
    steps = [
        PlanStep(
            id=f"demand_bind_{index}",
            operation="money.bind_seat",
            arguments={"order_id": order["order_id"], "user_id": Ref(step="p1_user")},
            depends_on=["p1_user"],
            risk="medium",
            reversibility="compensable",
            rollback="仅解绑本次原始收据证明的新席位；不撤销整单采购或他人授权。",
            saga_group="procurement",
        )
        for index, order in enumerate(orders, 1)
    ]
    return procurement, steps


async def attach(service, settings, subject, request, context, snapshot, plan):
    if not request.procurement:
        return snapshot, plan
    if not context or not plan or snapshot.get("status") != "awaiting_approval":
        raise ApprovalError(409, "procurement_confirmed_onboarding_required")
    if "demand_request_id" in request.procurement:
        procurement, steps = await attach_demand(service, subject, request, context)
        return combined(snapshot, plan, procurement, steps)
    purchase = ProcurementRequest.model_validate({"text": "入职附带采购", **request.procurement})
    if any(
        line.quantity != 1 or line.reuse_order_id or line.assignee_ids for line in purchase.lines
    ):
        raise ApprovalError(422, "onboarding_procurement_single_person_demand_required")
    if purchase.department_id and purchase.department_id != context["department_id"]:
        raise ApprovalError(403, "procurement_department_forbidden")
    jobs = getattr(service, "background_jobs", None)
    supplied_client = getattr(jobs, "provider_client", None)
    token = settings.provider_service_identity.get_secret_value()
    import hashlib

    from apps.api.auth import subject_from_credential

    identity = next(
        (
            i
            for i in settings.auth_credentials
            if i.token_sha256 == hashlib.sha256(token.encode()).hexdigest()
        ),
        None,
    )
    if not identity or subject_from_credential(identity).tenant != subject.tenant:
        raise ApprovalError(403, "procurement_supplier_tenant_mismatch")
    quotes = []
    seen = set()
    client = supplied_client or httpx.AsyncClient()
    try:
        for line in purchase.lines:
            if not line.quote or line.item_id in seen:
                raise ApprovalError(409, "procurement_explicit_quote_confirmation_required")
            q = await supplier.confirm_quote(
                client, settings.mockcorp_url, "Bearer " + token, line.quote
            )
            if q.tenant != subject.tenant or q.item_id != line.item_id or q.quantity != 1:
                raise ApprovalError(403, "procurement_quote_binding_mismatch")
            if q.available_seats < q.quantity:
                raise ApprovalError(409, "procurement_seat_capacity_insufficient")
            seen.add(line.item_id)
            quotes.append(q.model_dump(mode="json"))
    finally:
        if supplied_client is None:
            await client.aclose()
    total = sum(q["total_cents"] for q in quotes)
    if total != purchase.expected_total_cents:
        raise ApprovalError(409, "procurement_quote_changed_before_submit")
    async with service.connection() as conn:
        threshold, version = await policy.current_threshold(conn, subject.tenant)
        from core.procurement.constraints import reasons

        reviews = await reasons(conn, subject.tenant, context["department_id"], quotes)
        if reviews and not purchase.exception_reason:
            raise ApprovalError(409, "procurement_lead_exception_explanation_required")
    procurement = ProcurementContext(
        department_id=context["department_id"],
        requester_id=subject.id,
        total_cents=total,
        threshold_cents=threshold,
        policy_version=version,
        high_amount=total >= threshold,
        purpose=purchase.purpose,
        quotes=quotes,
        assignee_ids=request.target_person_ids,
        review_reasons=reviews,
        exception_reason=purchase.exception_reason,
    )
    money_plan = plan_for(procurement)
    from core.graph.contracts import PlanStep

    appended = list(money_plan.steps)
    for index, _q in enumerate(quotes, 1):
        appended.append(
            PlanStep(
                id=f"bind_{index}_1",
                operation="money.bind_seat",
                arguments={"order_id": Ref(step=f"order_{index}"), "user_id": Ref(step="p1_user")},
                depends_on=[f"order_{index}", "p1_user"],
                risk="medium",
                reversibility="compensable",
                rollback="仅解绑本次收据证明的新席位，不自动退款或删除既有资源。",
                saga_group="procurement",
            )
        )
    return combined(snapshot, plan, procurement, appended, money_plan)


def combined(snapshot, plan, procurement, appended, money_plan=None):
    from core.procurement.evidence import explain

    combined_plan = Plan(
        steps=[*plan.steps, *appended],
        saga_version=1,
        assumptions=[*plan.assumptions, *(money_plan.assumptions if money_plan else [])],
        warnings=[*plan.warnings, *(money_plan.warnings if money_plan else [])],
    )
    snapshot = {
        **snapshot,
        "procurement": procurement.model_dump(mode="json"),
        "evidence": [*snapshot.get("evidence", []), *explain()],
        "plan": {
            **snapshot["plan"],
            "steps": [*snapshot["plan"]["steps"], *[s.model_dump(mode="json") for s in appended]],
            "assumptions": combined_plan.assumptions,
            "warnings": combined_plan.warnings,
            "saga_version": 1,
        },
    }
    return snapshot, combined_plan


async def remaining_purchase(service, settings, subject, request, context, plan, original):
    """Compose once before preview; completed intent stays bound to its original receipt."""
    from core.graph.contracts import PlanStep
    from core.procurement.revisions import approval_amount

    prior = original["row"]["snapshot"]["procurement"]
    proof = original["proof"]["procurement"]
    paid = {o["item_id"]: o for o in proof["orders"]}
    delivered = {s["order_id"] for s in proof["seats"]}
    base = {"status": "awaiting_approval", "plan": plan.model_dump(mode="json")}
    if prior.get("source_demand"):
        if request.procurement != {"demand_request_id": prior["source_demand"]["request_id"]}:
            raise ApprovalError(409, "procurement_demand_binding_changed")
        purchase, appended = await attach_demand(service, subject, request, context)
        purchase = purchase.model_copy(
            update={
                "total_cents": 0,
                "approval_total_cents": approval_amount(prior),
                "source_revision": proof,
                "reused_licenses": [
                    o for o in purchase.reused_licenses if o["order_id"] not in delivered
                ],
            }
        )
    else:
        if "demand_request_id" in request.procurement:
            raise ApprovalError(409, "procurement_demand_binding_changed")
        supplied = ProcurementRequest.model_validate(
            {"text": "入职补正采购", **request.procurement}
        )
        if (
            len({line.item_id for line in supplied.lines}) != len(supplied.lines)
            or any(
                line.quantity != 1 or line.assignee_ids or line.reuse_order_id
                for line in supplied.lines
            )
            or not set(paid).issubset({line.item_id for line in supplied.lines})
        ):
            raise ApprovalError(409, "onboarding_retained_purchase_changed")
        pending = [line for line in supplied.lines if line.item_id not in paid]
        if pending:
            revised_request = request.model_copy(
                update={
                    "procurement": {
                        **request.procurement,
                        "lines": [line.model_dump(mode="json") for line in pending],
                    }
                }
            )
            fresh, _ = await attach(
                service, settings, subject, revised_request, context, base, plan
            )
            purchase = ProcurementContext.model_validate(fresh["procurement"])
        else:
            if supplied.expected_total_cents != 0:
                raise ApprovalError(409, "procurement_quote_changed_before_submit")
            async with service.connection() as conn:
                threshold, version = await policy.current_threshold(conn, subject.tenant)
            purchase = ProcurementContext(
                department_id=context["department_id"],
                requester_id=subject.id,
                total_cents=0,
                threshold_cents=threshold,
                policy_version=version,
                high_amount=False,
                purpose=supplied.purpose,
                quotes=[],
                assignee_ids=request.target_person_ids,
            )
        old_orders = {
            s.arguments["item"]: s
            for s in original["plan"].steps
            if s.operation == "money.create_order"
        }
        appended, quotes = [], []
        used = {s.id for s in original["plan"].steps}
        for q in purchase.quotes:
            old = old_orders.get(q["item_id"])
            sid = (
                old.id
                if old
                else next(f"order_{n}" for n in range(1, 41) if f"order_{n}" not in used)
            )
            used.add(sid)
            quotes.append({**q, "step_id": sid})
            appended.append(
                PlanStep(
                    id=sid,
                    operation="money.create_order",
                    arguments={
                        "item": q["item_id"],
                        "quantity": q["quantity"],
                        "unit_price_cents": q["unit_price_cents"],
                        "quote": q["quote"],
                    },
                    risk="high",
                    reversibility="compensable",
                    saga_group="procurement",
                    rollback="退款须经原订单核验与独立批准，不自动退款。",
                )
            )
        quotes.sort(key=lambda q: q["step_id"])
        for item in paid:
            if item not in old_orders:
                raise ApprovalError(409, "onboarding_retained_purchase_changed")
            appended.append(old_orders[item])
        for order in list(appended):
            number = order.id.removeprefix("order_")
            appended.append(
                PlanStep(
                    id=f"bind_{number}_1",
                    operation="money.bind_seat",
                    arguments={"order_id": Ref(step=order.id), "user_id": Ref(step="p1_user")},
                    depends_on=[order.id, "p1_user"],
                    risk="medium",
                    reversibility="compensable",
                    saga_group="procurement",
                    rollback="仅解绑本次成功收据证明的新席位。",
                )
            )
        amount = max(approval_amount(prior), purchase.total_cents + proof["paid_cents"])
        purchase = purchase.model_copy(
            update={
                "quotes": quotes,
                "source_revision": proof,
                "approval_total_cents": amount,
                "high_amount": amount >= purchase.threshold_cents or prior["high_amount"],
                "reused_licenses": [
                    {
                        "item_id": o["item_id"],
                        "order_id": o["order_id"],
                        "quantity": 1,
                        "receipt_key": o["receipt_key"],
                    }
                    for o in paid.values()
                    if o["order_id"] not in delivered
                ],
            }
        )
    return purchase, Plan(
        steps=[*plan.steps, *appended],
        saga_version=1,
        assumptions=plan.assumptions,
        warnings=plan.warnings,
    )
