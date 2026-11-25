"""P7 procurement intake: trusted facts, quote, frozen threshold, one step per line item."""

from __future__ import annotations

from contextlib import nullcontext
from typing import Literal

from core.errors import ApprovalError
from core.graph.approval_service import digest
from core.graph.contracts import Plan, PlanStep, QuoteVersionBinding, Ref, StrictModel
from core.graph.requests import RequestEnvelope
from core.memory.organization import ensure_active_member, managed_departments_for
from core.procurement import policy as threshold_policy
from core.procurement import supplier
from pydantic import Field, model_validator

MAX_LINES = 5


async def candidate_scope(conn, subject):
    """The existing procurement people scope, shared with workspace capabilities."""
    member = await ensure_active_member(conn, subject)
    departments = (
        await managed_departments_for(conn, subject) if subject.has_role("team_lead", "hr") else []
    )
    return member, departments


class ProcurementRequest(RequestEnvelope):
    """A procurement envelope that cannot be confused with an onboarding request.

    `PlanningRequest` stays Literal["onboarding"]; widening it would let a client
    submit procurement facts into the onboarding planner. This is a sibling type
    handled by the same ApprovalService, not a second approval system.
    """

    business_type: Literal["procurement"] = "procurement"
    lines: list[ProcurementLine] = Field(min_length=1, max_length=MAX_LINES)
    purpose: str = Field(min_length=1, max_length=500)
    department_id: str | None = Field(default=None, max_length=100)
    assignee_ids: list[str] = Field(default_factory=list, max_length=10)
    # What the requester was shown. A mismatch means the amount changed between
    # the quote they looked at and the plan that would actually be frozen.
    expected_total_cents: int = Field(strict=True, ge=0)
    payment_proof: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$", exclude_if=lambda value: value is None
    )
    exception_reason: str | None = Field(default=None, min_length=1, max_length=500)
    onboarding_person_ids: list[str] = Field(default_factory=list, max_length=10)

    def facts_for_storage(self) -> ProcurementFacts:
        return ProcurementFacts(
            lines=self.lines,
            purpose=self.purpose,
            department_id=self.department_id,
            assignee_ids=self.assignee_ids,
            exception_reason=self.exception_reason,
            onboarding_person_ids=self.onboarding_person_ids,
        )


class RevisionRequest(ProcurementRequest):
    # Only /revise and its read-only allocation review accept this opt-in.
    allocation_review: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$", exclude_if=lambda v: v is None
    )
    allocation_order_id: str | None = Field(
        default=None, min_length=1, max_length=100, exclude_if=lambda v: v is None
    )

    @model_validator(mode="after")
    def review_requires_order(self):
        if "allocation_review" in self.model_fields_set and self.allocation_order_id is None:
            raise ValueError("procurement_allocation_review_requires_order")
        return self


class ReuseAllocation(StrictModel):
    order_id: str = Field(min_length=1, max_length=100)
    assignee_ids: list[str] = Field(min_length=1, max_length=10)


class ProcurementLine(StrictModel):
    item_id: str = Field(min_length=1, max_length=64)
    quantity: int = Field(strict=True, ge=1, le=1000)
    quote: str | None = Field(default=None, max_length=8192)
    assignee_ids: list[str] = Field(default_factory=list, max_length=10)
    reuse_order_id: str | None = Field(default=None, max_length=100)
    reuse_allocations: list[ReuseAllocation] | None = Field(
        default=None, max_length=5, exclude_if=lambda value: value is None
    )


class ProcurementFacts(StrictModel):
    """What the requester may state. Price, balance and routing are not here."""

    lines: list[ProcurementLine] = Field(min_length=1, max_length=MAX_LINES)
    purpose: str = Field(min_length=1, max_length=500)
    department_id: str | None = Field(default=None, max_length=100)
    assignee_ids: list[str] = Field(default_factory=list, max_length=10)
    exception_reason: str | None = Field(default=None, min_length=1, max_length=500)
    onboarding_person_ids: list[str] = Field(default_factory=list, max_length=10)


class ProcurementContext(StrictModel):
    """Server-derived, frozen into the snapshot. Never accepted from the client."""

    version: int = 1
    department_id: str = Field(min_length=1)
    requester_id: str = Field(min_length=1)
    total_cents: int = Field(strict=True, ge=0)
    currency: str = "CNY"
    policy_version: str = Field(min_length=1)
    threshold_cents: int = Field(strict=True, ge=0)
    high_amount: bool
    purpose: str = Field(min_length=1)
    quotes: list[dict]
    assignee_ids: list[str] = Field(default_factory=list)
    assignments: dict[str, list[dict]] = Field(default_factory=dict)
    reused_licenses: list[dict] = Field(default_factory=list)
    review_reasons: list[str] = Field(default_factory=list)
    refund: dict | None = None
    exception_reason: str | None = None
    onboarding_person_ids: list[str] = Field(default_factory=list)
    source_demand: dict | None = None
    allocation_order_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
    source_revision: dict | None = Field(default=None, exclude_if=lambda value: value is None)
    approval_total_cents: int | None = Field(
        default=None, strict=True, ge=0, exclude_if=lambda value: value is None
    )
    purchase_assignments: dict[str, list[dict]] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


def plan_for(context: ProcurementContext) -> Plan:
    """One `money.create_order` per line, each carrying its own signed quote.

    The approval amount is the sum over every line, so a multi-line request cannot
    present itself as several cheaper orders. Lines are not merged because each
    supplier order needs its own quote, price and idempotency key.
    """
    steps = []
    for index, item in enumerate(context.quotes, 1):
        steps.append(
            PlanStep(
                id=f"order_{index}",
                operation="money.create_order",
                arguments={
                    "item": item["item_id"],
                    "quantity": item["quantity"],
                    "unit_price_cents": item["unit_price_cents"],
                    "quote": item["quote"],
                },
                risk="high",
                reversibility="compensable",
                rollback="按原订单金额退款，保留订单、退款与账务分录。",
                saga_group="procurement",
            )
        )
        for person_index, person in enumerate(
            (context.purchase_assignments or context.assignments).get(item["item_id"], []), 1
        ):
            steps.append(
                PlanStep(
                    id=f"bind_{index}_{person_index}",
                    operation="money.bind_seat",
                    arguments={
                        "order_id": Ref(step=f"order_{index}"),
                        "user_id": person["identity_user_id"],
                    },
                    depends_on=[f"order_{index}"],
                    risk="medium",
                    reversibility="compensable",
                    rollback="仅解绑原收据证明本申请新绑定的席位；不自动退款。",
                    saga_group="procurement",
                )
            )
    for index, license in enumerate(context.reused_licenses, 1):
        for person_index, person in enumerate(
            license.get("assignments", context.assignments[license["item_id"]]), 1
        ):
            steps.append(
                PlanStep(
                    id=f"reuse_{index}_{person_index}",
                    operation="money.bind_seat",
                    arguments={
                        "order_id": license["order_id"],
                        "user_id": person["identity_user_id"],
                    },
                    risk="medium",
                    reversibility="compensable",
                    rollback="仅撤销本次新绑定席位；绝不退款或撤销复用许可。",
                    saga_group="procurement",
                )
            )
    if not steps:
        raise ApprovalError(409, "procurement_no_remaining_actions")
    return Plan(
        steps=steps,
        saga_version=1,
        assumptions=[
            f"总额 {context.total_cents} 分按 {context.policy_version} 路由，"
            f"提交阈值 {context.threshold_cents} 分保留解释；执行前重验现行规则。"
        ],
        warnings=[
            "价格来自供应方签名报价，申请人无法修改。",
            "报价到期、目录改价或余额不足时供应方拒绝下单；需重新报价并重新审批。",
        ],
    )


def quote_bindings(context: ProcurementContext) -> dict[str, QuoteVersionBinding]:
    return {
        item.get("step_id", f"order_{index}"): supplier.Quote.model_validate(
            {k: v for k, v in item.items() if k != "step_id"}
        ).binding()
        for index, item in enumerate(context.quotes, 1)
    }


def snapshot_for(context: ProcurementContext) -> dict:
    """Frozen, redacted approval snapshot. No executable price lives outside it."""
    from core.procurement.evidence import explain

    return {
        "status": "awaiting_approval",
        "business_type": "procurement",
        "plan": plan_for(context).model_dump(mode="json"),
        "procurement": context.model_dump(mode="json"),
        "facts": context.model_dump(mode="json"),
        "evidence": explain(),
    }


def verify_reported_total(request: ProcurementRequest, context: ProcurementContext) -> None:
    if request.expected_total_cents != context.total_cents:
        raise ApprovalError(409, "procurement_quote_changed_before_submit")


async def reusable_license(conn, tenant, department, order_id, item_id, quantity):
    """Read eligibility and free capacity for one explicitly addressed department license."""
    from datetime import UTC, datetime, timedelta

    row = await (
        await conn.execute(
            "SELECT s.state->'orders'->%s AS license, "
            "(SELECT count(*) FROM jsonb_each(s.state->'seats') seat WHERE "
            "seat.value->>'order_id'=%s AND seat.value->'active'='true'::jsonb) AS occupied "
            "FROM mockcorp_state s JOIN mockcorp_asset_metadata m ON m.tenant=s.tenant "
            "AND m.system='money' AND m.resource_id=%s WHERE s.tenant=%s AND "
            "m.department_id=%s AND m.data->>'cost_department_id'=%s AND "
            "m.data->>'currency'='CNY' AND m.data->>'subscription_status'='active'",
            (order_id, order_id, order_id, tenant, department, department),
        )
    ).fetchone()
    license = (row or {}).get("license") or {}
    if license.get("id") != order_id or license.get("item") != item_id or license["refunded_cents"]:
        raise ApprovalError(409, "procurement_reuse_license_unqualified")
    try:
        valid_until = datetime.fromisoformat(license.get("purchased_at")) + timedelta(days=365)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ApprovalError(409, "procurement_reuse_license_unqualified") from exc
    if valid_until.tzinfo is None or valid_until <= datetime.now(UTC):
        raise ApprovalError(409, "procurement_reuse_license_unqualified")
    available = license["quantity"] - row["occupied"]
    if quantity > available:
        raise ApprovalError(409, "procurement_reuse_license_capacity_changed")
    return {
        "order_id": order_id, "item_id": item_id, "quantity": quantity,
        "available": available, "valid_until": valid_until.isoformat(),
    }


async def eligible_money_links(conn, tenant, person_id, department):
    return await (
        await conn.execute(
            "SELECT a.external_id,a.identity_user_id,l.version AS link_version "
            "FROM asset_account_links l JOIN mockcorp_accounts a USING(tenant,system,external_id) "
            "JOIN org_members m ON m.tenant=l.tenant AND m.id=l.person_id "
            "JOIN mockcorp_state s ON s.tenant=a.tenant WHERE l.tenant=%s AND l.person_id=%s "
            "AND l.system='money' AND l.status='confirmed' AND m.active AND m.department_id=%s "
            "AND a.department_id=m.department_id AND a.data->>'kind'='personnel' "
            "AND a.data->>'protected'='false' "
            "AND (s.state->'users'->a.identity_user_id->>'active')::boolean",
            (tenant, person_id, department),
        )
    ).fetchall()


async def resolve(
    service,
    subject,
    facts: ProcurementFacts,
    *,
    client,
    base_url: str,
    bearer: str,
    source_revision=None,
    confirmed_quotes=None,
    connection=None,
    new_assignees_only=False,
    excluded_people: set[str] | None = None,
) -> tuple[ProcurementFacts, ProcurementContext]:
    """Resolve department, fetch trusted quotes, freeze the applicable threshold."""
    def read_connection():
        return nullcontext(connection) if connection is not None else service.connection()

    async with read_connection() as conn:
        member = await ensure_active_member(conn, subject)
        if not member:
            raise ApprovalError(403, "procurement_org_membership_required")
        department = facts.department_id or member["department_id"]
        managed = await managed_departments_for(conn, subject)
        if department != member["department_id"] and department not in managed:
            raise ApprovalError(403, "procurement_department_forbidden")
        dept = await (
            await conn.execute(
                "SELECT id FROM org_departments WHERE tenant=%s AND id=%s AND active",
                (subject.tenant, department),
            )
        ).fetchone()
        if not dept:
            raise ApprovalError(403, "procurement_department_unknown")
        assignments = {}
        if facts.onboarding_person_ids:
            targets = facts.onboarding_person_ids
            if (
                len(set(targets)) != len(targets)
                or not subject.has_role("hr", "team_lead")
                or department not in managed
                or facts.assignee_ids
                or any(
                    line.assignee_ids or line.reuse_order_id or line.quantity != len(targets)
                    for line in facts.lines
                )
            ):
                raise ApprovalError(403, "procurement_onboarding_demand_scope_invalid")
            people = await (
                await conn.execute(
                    "SELECT h.person_id FROM hr_personnel_records h JOIN org_members m "
                    "ON m.tenant=h.tenant AND m.id=h.person_id WHERE h.tenant=%s "
                    "AND h.person_id=ANY(%s) AND h.status='confirmed' AND m.active "
                    "AND m.department_id=%s",
                    (subject.tenant, targets, department),
                )
            ).fetchall()
            if len(people) != len(targets):
                raise ApprovalError(409, "procurement_onboarding_hr_confirmation_required")
        for line in facts.lines:
            people = line.assignee_ids or facts.assignee_ids
            if not people and line.quantity == 1 and not facts.onboarding_person_ids:
                people = [subject.id]
            if len(set(people)) != len(people) or len(people) > line.quantity:
                raise ApprovalError(422, "procurement_assignee_quantity_invalid")
            assignments[line.item_id] = []
            for person in people:
                active = await (
                    await conn.execute(
                        "SELECT department_id FROM org_members WHERE tenant=%s AND id=%s AND "
                        "active",
                        (subject.tenant, person),
                    )
                ).fetchone()
                if (
                    not active
                    or active["department_id"] != department
                    or (
                        person != subject.id
                        and not (subject.has_role("team_lead", "hr") and department in managed)
                    )
                ):
                    raise ApprovalError(403, "procurement_assignee_forbidden")
                links = await eligible_money_links(conn, subject.tenant, person, department)
                if len(links) != 1:
                    raise ApprovalError(409, "procurement_assignee_mapping_required")
                assignments[line.item_id].append({"person_id": person, **dict(links[0])})
        threshold_cents, policy_version = await threshold_policy.current_threshold(
            conn, subject.tenant
        )
        from core.procurement.constraints import check_duplicates, reasons

        retained_counts = {}
        if source_revision:
            for line in facts.lines:
                if line.reuse_order_id:
                    kept = {
                        s["identity_user_id"]
                        for s in source_revision["seats"]
                        if s["order_id"] == line.reuse_order_id and s["item_id"] == line.item_id
                    }
                    retained_counts[line.item_id] = sum(
                        p["identity_user_id"] in kept for p in assignments[line.item_id]
                    )
                    if new_assignees_only and (
                        retained_counts[line.item_id]
                        or any(
                            p["person_id"] in (excluded_people or ())
                            for p in assignments[line.item_id]
                        )
                    ):
                        raise ApprovalError(409, "procurement_assignee_already_licensed")
                    assignments[line.item_id] = [
                        p for p in assignments[line.item_id] if p["identity_user_id"] not in kept
                    ]
        await check_duplicates(conn, subject.tenant, assignments)
        review_lines = []
        for line in facts.lines:
            reused = sum(len(a.assignee_ids) for a in line.reuse_allocations or [])
            if line.reuse_allocations and (line.reuse_order_id or source_revision):
                raise ApprovalError(422, "procurement_mixed_revision_requires_original_reuse")
            if line.quantity > reused:
                review_lines.append({**line.model_dump(), "quantity": line.quantity - reused})
        reviews = await reasons(conn, subject.tenant, department, review_lines)
        if reviews and not facts.exception_reason:
            raise ApprovalError(409, "procurement_lead_exception_explanation_required")

    seen: set[str] = set()
    quotes = []
    reused_licenses = []
    purchase_assignments = {} if any(line.reuse_allocations for line in facts.lines) else None
    for line in facts.lines:
        if line.item_id in seen:
            raise ApprovalError(422, "procurement_duplicate_item")
        seen.add(line.item_id)
        reused_people = []
        reuse_orders = [a.order_id for a in line.reuse_allocations or []]
        if len(set(reuse_orders)) != len(reuse_orders):
            raise ApprovalError(422, "procurement_duplicate_reuse_order")
        for allocation in line.reuse_allocations or []:
            reused_people.extend(allocation.assignee_ids)
            if len(set(reused_people)) != len(reused_people) or not set(reused_people) <= {
                p["person_id"] for p in assignments[line.item_id]
            }:
                raise ApprovalError(422, "procurement_reuse_assignee_invalid")
            nested = facts.model_copy(
                update={
                    "lines": [
                        ProcurementLine(
                            item_id=line.item_id,
                            quantity=len(allocation.assignee_ids),
                            assignee_ids=allocation.assignee_ids,
                            reuse_order_id=allocation.order_id,
                        )
                    ],
                    "onboarding_person_ids": [],
                }
            )
            _, reused = await resolve(
                service,
                subject,
                nested,
                client=client,
                base_url=base_url,
                bearer=bearer,
                confirmed_quotes=confirmed_quotes,
            )
            reused_licenses.extend(
                [
                    {**license, "assignments": reused.assignments[line.item_id]}
                    for license in reused.reused_licenses
                ]
            )
        purchase_quantity = line.quantity - len(reused_people)
        if purchase_quantity < 0:
            raise ApprovalError(422, "procurement_assignee_quantity_invalid")
        if purchase_assignments is not None:
            purchase_assignments[line.item_id] = [
                p for p in assignments[line.item_id] if p["person_id"] not in reused_people
            ]
        if line.reuse_allocations and purchase_quantity == 0:
            continue
        if line.reuse_order_id:
            new_seats = len(assignments[line.item_id])
            if new_seats + retained_counts.get(line.item_id, 0) != line.quantity:
                raise ApprovalError(409, "procurement_reuse_license_unqualified")
            async with read_connection() as conn:
                license = await reusable_license(
                    conn, subject.tenant, department, line.reuse_order_id, line.item_id, new_seats
                )
            if new_seats:
                reused_licenses.append(license)
            continue
        if not line.quote:
            raise ApprovalError(409, "procurement_explicit_quote_confirmation_required")
        # Only an internal caller may pass server-fetched quotes while rechecking
        # database scope on its submission transaction. Never populated from HTTP input.
        q = (
            confirmed_quotes[line.quote]
            if confirmed_quotes is not None
            else await supplier.confirm_quote(client, base_url, bearer, line.quote)
        )
        if confirmed_quotes is not None:
            from datetime import UTC, datetime

            if q.expires_at <= datetime.now(UTC).timestamp():
                raise ApprovalError(409, "procurement_quote_expired")
        if (
            q.tenant != subject.tenant
            or q.item_id != line.item_id
            or q.quantity != purchase_quantity
        ):
            raise ApprovalError(403, "procurement_quote_binding_mismatch")
        if q.available_seats < q.quantity:
            raise ApprovalError(409, "procurement_seat_capacity_insufficient")
        quotes.append(q.model_dump(mode="json"))

    total = sum(item["total_cents"] for item in quotes)
    context = ProcurementContext(
        department_id=department,
        requester_id=subject.id,
        total_cents=total,
        policy_version=policy_version,
        threshold_cents=threshold_cents,
        high_amount=total + (source_revision or {}).get("paid_cents", 0) >= threshold_cents,
        purpose=facts.purpose,
        quotes=quotes,
        assignee_ids=list(facts.assignee_ids),
        assignments=assignments,
        reused_licenses=reused_licenses,
        review_reasons=reviews,
        exception_reason=facts.exception_reason,
        onboarding_person_ids=facts.onboarding_person_ids,
        source_revision=source_revision,
        purchase_assignments=purchase_assignments,
    )
    return facts, context


def initial_replay_fingerprint(request: ProcurementRequest) -> tuple[int, str]:
    """Bind the user's procurement confirmation, not a server-filled date.

    An explicitly supplied ``today`` is a confirmed field and remains bound. An
    omitted value is a runtime planning default, so it must not change the
    identity of a retried business operation.
    """
    payload = request.model_dump(mode="json")
    if "today" not in request.model_fields_set:
        payload.pop("today", None)
    return 1, digest({"contract": "p7.initial-procurement", "version": 1, "payload": payload})


def manifest(context: ProcurementContext) -> dict:
    """Stable, redaction-safe summary reused by the approval card and list view."""
    return {
        **(
            {
                "approval_total_cents": max(
                    context.approval_total_cents or 0,
                    context.total_cents + (context.source_revision or {}).get("paid_cents", 0),
                    (context.source_demand or {}).get("total_cents", 0),
                ),
                "paid_cents": (context.source_demand or {}).get(
                    "total_cents", (context.source_revision or {}).get("paid_cents", 0)
                ),
                "remaining_payable_cents": 0 if context.source_demand else context.total_cents,
            }
            if context.approval_total_cents is not None
            or context.source_revision
            or context.source_demand
            else {}
        ),
        "total_cents": 0 if context.source_demand else context.total_cents,
        "currency": context.currency,
        "high_amount": context.high_amount,
        "threshold_cents": context.threshold_cents,
        "policy_version": context.policy_version,
        "purpose": context.purpose,
        "items": [
            {
                "item_id": item["item_id"],
                "name": item["name"],
                "vendor": item["vendor"],
                "quantity": item["quantity"],
                "unit_price_cents": item["unit_price_cents"],
                "total_cents": item["total_cents"],
                "valid_until": item["valid_until"],
                "assignee_ids": [
                    p["person_id"]
                    for p in (context.purchase_assignments or context.assignments).get(
                        item["item_id"], []
                    )
                ],
            }
            for item in context.quotes
        ],
        "reused_licenses": [
            {
                "item_id": license["item_id"],
                "order_id": license["order_id"],
                "quantity": license["quantity"],
                "total_cents": 0,
                "valid_until": license.get("valid_until"),
                "assignee_ids": [
                    p["person_id"]
                    for p in license.get(
                        "assignments", context.assignments.get(license["item_id"], [])
                    )
                ],
            }
            for license in context.reused_licenses
        ],
        "digest": digest(context.model_dump(mode="json")),
    }
