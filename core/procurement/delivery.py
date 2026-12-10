"""Receipt-backed projections and current person/license checks; no second executor."""

from datetime import UTC, datetime, timedelta

from core.errors import ApprovalError
from core.procurement.intake import (
    binding_recipient,
    eligible_money_links,
    free_license_seats,
    license_usage,
)
from core.procurement.seat_capacity import refund_state
from psycopg.types.json import Jsonb


async def verify_assignments(conn, row):
    from core.procurement.receipt_evidence import CONTRADICTION

    context = row["snapshot"]["procurement"]
    saved = await (
        await conn.execute("SELECT journal FROM execution_runs WHERE request_id=%s", (row["id"],))
    ).fetchone()
    completed = {
        e["step_id"]
        for e in (saved or {}).get("journal", {}).get("steps", [])
        if e.get("status") == "succeeded"
    }
    pending = [
        s["arguments"]
        for s in row["snapshot"]["plan"]["steps"]
        if s["operation"] == "money.bind_seat" and s["id"] not in completed
    ]
    department = context["department_id"]
    for people in context.get("assignments", {}).values():
        for person in people:
            if not any(p.get("user_id") == person["identity_user_id"] for p in pending):
                continue
            links = await eligible_money_links(conn, row["tenant"], person["person_id"], department)
            if len(links) != 1 or any(
                links[0][field] != person[field]
                for field in ("external_id", "identity_user_id", "link_version")
            ):
                raise ApprovalError(409, "procurement_assignee_authority_changed")
    for license in context.get("reused_licenses", []):
        bindings = [p for p in pending if p.get("order_id") == license["order_id"]]
        if not bindings:
            continue
        current = await (
            await conn.execute(
                "SELECT m.data,s.state->'orders'->%s AS license FROM mockcorp_asset_metadata m "
                "JOIN mockcorp_state s USING(tenant) WHERE m.tenant=%s AND m.system='money' AND"
                " m.resource_id=%s AND m.department_id=%s",
                (license["order_id"], row["tenant"], license["order_id"], context["department_id"]),
            )
        ).fetchone()
        order = (current or {}).get("license")
        if (
            not current
            or current["data"].get("subscription_status") != "active"
            or not order
            or refund_state(order).blocked
            or order["item"] != license["item_id"]
        ):
            raise ApprovalError(409, "procurement_reuse_license_changed")
        if not order.get("purchased_at") or datetime.fromisoformat(
            order["purchased_at"]
        ) + timedelta(days=365) <= datetime.now(UTC):
            raise ApprovalError(409, "procurement_reuse_license_expired_or_unknown")
        order_id = license["order_id"]
        usage = (
            await license_usage(conn, row["tenant"], [order_id], exclude_request_id=row["id"])
        )[order_id]
        people = {
            person
            for binding in bindings
            if (
                person := binding_recipient(
                    row["snapshot"], license["item_id"], binding.get("user_id")
                )
            )
        }
        reserved = people.intersection(usage["reserved_people"])
        if reserved:
            sources = {
                rid for person in reserved for rid in usage["reserved_sources"].get(person, ())
            }
            # This check also runs under the supplier stock lock. No policy IO here.
            owners = await (
                await conn.execute(
                    "SELECT requester FROM approval_requests WHERE tenant=%s AND id=ANY(%s)",
                    (row["tenant"], list(sources)),
                )
            ).fetchall()
            reason = (
                CONTRADICTION
                if sources
                and len(owners) == len(sources)
                and all(source["requester"] == row["requester"] for source in owners)
                else "procurement_reuse_license_capacity_changed"
            )
            raise ApprovalError(409, reason)
        if len(bindings) > free_license_seats(order["quantity"], usage):
            raise ApprovalError(409, "procurement_reuse_license_capacity_changed")


async def persist_effects(conn, row, journal):
    """Project only orders whose original persisted supplier receipt proves success."""
    context = row["snapshot"]["procurement"]
    for entry in journal.get("steps", []):
        if entry.get("operation") != "money.create_order" or entry.get("status") != "succeeded":
            continue
        receipt = await (
            await conn.execute(
                "SELECT response FROM mockcorp_receipts WHERE tenant=%s AND key=%s AND "
                "status_code=201",
                (row["tenant"], entry["key"]),
            )
        ).fetchone()
        if not receipt or receipt["response"]["result"]["id"] != entry["result"]["id"]:
            raise ApprovalError(409, "procurement_order_receipt_unproven")
        facts = {
            "currency": "CNY",
            "cost_department_id": context["department_id"],
            "subscription_id": None,
            "subscription_status": "active",
            "renewal": "unknown",
            "next_charge_cents": None,
            "next_charge_at": None,
            "costs_complete": False,
        }
        original = receipt["response"]["result"]
        if (
            original.get("billing_model") == "fixed_term_prepaid"
            and original.get("renewal") == "disabled"
            and original.get("next_charge_cents") == 0
            and type(original.get("term_days")) is int
            and original["term_days"] > 0
        ):
            facts.update(renewal="disabled", next_charge_cents=0, costs_complete=True)
        prior = await (
            await conn.execute(
                "SELECT department_id,data FROM mockcorp_asset_metadata WHERE tenant=%s "
                "AND system='money' AND resource_id=%s",
                (row["tenant"], entry["result"]["id"]),
            )
        ).fetchone()
        if prior and (
            prior["department_id"] != context["department_id"]
            or prior["data"].get("currency") != "CNY"
            or prior["data"].get("cost_department_id") != context["department_id"]
        ):
            raise ApprovalError(409, "procurement_order_ownership_projection_conflict")
        await conn.execute(
            "INSERT INTO "
            "mockcorp_asset_metadata(tenant,system,resource_type,resource_id,department_id,data,version)"
            " VALUES(%s,'money','license',%s,%s,%s,1) ON CONFLICT DO NOTHING",
            (row["tenant"], entry["result"]["id"], context["department_id"], Jsonb(facts)),
        )


def delivery_person(snapshot, context, entries, step_id):
    steps = {s["id"]: s for s in snapshot["plan"]["steps"]}
    user = steps.get(step_id, {}).get("arguments", {}).get("user_id")
    for people in context.get("assignments", {}).values():
        for person in people:
            if person["identity_user_id"] == user:
                return person["person_id"]
    # A P5 seat references the new account, rather than a pre-existing mapping.
    # Resolve only the original single-person compiler's successful account step.
    records = (snapshot.get("onboarding_p5") or {}).get("hr_records", [])
    if (
        user == {"step": "p1_user", "field": "id"}
        and len(records) == 1
        and context.get("assignee_ids") == [records[0]["person_id"]]
        and steps.get("p1_user", {}).get("operation") == "identity.create_user"
        and any(
            e["step_id"] == "p1_user"
            and e.get("operation") == "identity.create_user"
            and e.get("status") == "succeeded"
            and not e.get("outcome_unknown")
            and (e.get("result") or {}).get("id")
            for e in entries
        )
    ):
        return records[0]["person_id"]
    return None


async def source_seat_evidence(conn, service, source, *, subject=None):
    """Internal, receipt-backed evidence. The caller must authorize the source first."""
    from core.procurement.paid_allocation import allocation_children, single_purchase
    from core.procurement.receipt_evidence import inspect_effects
    from core.procurement.revisions import source_row

    context = source["snapshot"]["procurement"]
    local, reason = await inspect_effects(conn, service, source, historical=True, allocation=True)
    orders = [dict(order, paid_cents=order["total_cents"]) for order in local["orders"]]
    deliveries = {}

    def add(row, seats, retained=None, targets=None):
        for seat in seats:
            if targets is not None and (seat["order_id"], seat["item_id"]) not in targets:
                continue
            if retained is not None and {
                k: v for k, v in seat.items() if k != "value"
            } != retained.get(seat["seat_id"]):
                continue
            person = binding_recipient(row["snapshot"], seat["item_id"], seat["identity_user_id"])
            deliveries.setdefault(seat["seat_id"], dict(seat, person_id=person))

    add(source, local["seats"])
    if preserved := context.get("source_revision"):
        retained = {seat["seat_id"]: seat for seat in preserved.get("seats", [])}
        visited, child = {source["id"]}, source
        while inherited := child["snapshot"]["procurement"].get("source_revision"):
            parent = await source_row(conn, child, inherited, visited)
            if subject is not None:
                await service.readable(parent, subject, conn=conn)
            prior, _ = await inspect_effects(
                conn, service, parent, historical=True, allocation=True
            )
            add(parent, prior["seats"], retained=retained)
            visited.add(parent["id"])
            child = parent
    if single_purchase(source) and len(orders) == 1 and subject is not None:
        order = orders[0]
        item_id, order_id = order["item_id"], order["order_id"]
        try:
            async for child in allocation_children(
                conn, service, subject, source, item_id, order_id, include_ordinary=True
            ):
                proof, issue = await inspect_effects(
                    conn, service, child, historical=True, allocation=True
                )
                add(child, proof["seats"], targets={(order_id, item_id)})
                if child["status"] not in {
                    "succeeded",
                    "blocked",
                    "rejected",
                    "expired",
                    "cancelled",
                }:
                    issue = "procurement_allocation_batch_in_progress"
                reason = reason or issue
        except ApprovalError as exc:
            if exc.status not in {403, 404, 409}:
                raise
            reason = reason or exc.detail
    return {"orders": orders, "deliveries": list(deliveries.values()), "reason": reason}


async def source_paid_orders(conn, service, source):
    return (await source_seat_evidence(conn, service, source))["orders"]


async def current_seat(conn, source, historical_delivery):
    """Internal holder proof; only its authorized projection may leave the server."""
    from core.procurement.receipt_evidence import seat_readback
    from core.tools.preview_auth import digest

    unknown = dict(status="unverified", person_id=None, value=None, resource_version=None)
    try:
        state, revision = await seat_readback(
            conn,
            source["tenant"],
            historical_delivery["value"],
            historical_delivery["receipt_key"],
            allow_inactive=True,
        )
    except ApprovalError as exc:
        if exc.status != 409:
            raise
        return unknown
    if state.get("active") is False:
        return dict(
            unknown, status="inactive", value=state, resource_version=digest([revision, state])
        )
    department = source["snapshot"]["procurement"]["department_id"]
    mappings = await (
        await conn.execute(
            "SELECT l.person_id,l.status,m.active,m.department_id,a.department_id AS account_dept, "
            "a.data,(s.state->'users'->a.identity_user_id->'active'='true') AS user_active "
            "FROM mockcorp_accounts a JOIN asset_account_links l USING(tenant,system,external_id) "
            "JOIN org_members m ON m.tenant=l.tenant AND m.id=l.person_id "
            "JOIN mockcorp_state s ON s.tenant=a.tenant "
            "WHERE a.tenant=%s AND a.system='money' AND a.identity_user_id=%s "
            "AND l.status<>'retired' LIMIT 2",
            (source["tenant"], state["user_id"]),
        )
    ).fetchall()
    if len(mappings) != 1:
        return unknown
    mapping = mappings[0]
    if not mapping["active"] or not mapping["user_active"]:
        return dict(unknown, status="inactive")
    if (
        mapping["status"] != "confirmed"
        or mapping["department_id"] != department
        or mapping["account_dept"] != department
        or mapping["data"].get("kind") != "personnel"
        or mapping["data"].get("protected") is not False
    ):
        return unknown
    return dict(
        status="verified",
        person_id=mapping["person_id"],
        value=state,
        resource_version=digest([revision, state]),
    )


async def seat_aftercare_projection(conn, service, subject, source):
    """Separate immutable delivery from currently proven and visible holders."""
    from core.procurement.intake import directory_people

    history, holders = [], []
    result = dict(historical_deliveries=history, current_holders=holders)
    try:
        proof = await source_seat_evidence(conn, service, source, subject=subject)
    except ApprovalError as exc:
        if exc.status not in {403, 404, 409}:
            raise
        return result
    current = [(seat, await current_seat(conn, source, seat)) for seat in proof["deliveries"]]
    people = sorted({p for s, h in current for p in (s["person_id"], h["person_id"]) if p})
    _, roster = await directory_people(conn, subject, person_ids=people)
    visible = {row["id"] for row in roster}
    for seat, holder in current:
        ref = {key: seat[key] for key in ("seat_id", "order_id", "item_id")}
        person = seat["person_id"]
        history.append(
            dict(
                ref,
                source_request_id=seat["source_id"],
                person_id=person if person in visible else None,
            )
        )
        person = holder["person_id"]
        holders.append(
            dict(
                ref,
                person_id=person if person in visible else None,
                status="not_visible" if person and person not in visible else holder["status"],
            )
        )
    return result


def summary(row, journal, *, settled=()):
    context = row["snapshot"]["procurement"]
    entries = (journal or {}).get("steps", [])
    if context.get("refund"):
        refunded = [
            e for e in entries if e["operation"] == "money.refund" and e["status"] == "succeeded"
        ]
        return {
            "status": "delivered" if refunded else "awaiting_refund",
            "owner_id": row["requester"],
            "refund": context["refund"],
            "refund_ids": [e["result"]["id"] for e in refunded],
        }
    paid = [
        e for e in entries if e["operation"] == "money.create_order" and e["status"] == "succeeded"
    ]
    bound = [
        e for e in entries if e["operation"] == "money.bind_seat" and e["status"] == "succeeded"
    ]
    retained = context.get("source_revision") or {}
    preserved_seats = retained.get("seats", [])
    delivered = len(bound) + len(preserved_seats)
    expected = (
        sum(q["quantity"] for q in context["quotes"])
        + sum(q["quantity"] for q in context.get("reused_licenses", []))
        + len(preserved_seats)
    )
    unknown = [
        e["step_id"] for e in entries if e.get("outcome_unknown") and e["step_id"] not in settled
    ]
    state = (
        "needs_reconciliation"
        if unknown
        else "delivered"
        if delivered == expected
        else "partially_delivered"
        if delivered
        else "purchased_unassigned"
        if paid
        else "awaiting_purchase_or_reuse"
    )
    return {
        "status": state,
        "owner_id": row["requester"],
        "expected_seats": expected,
        "delivered_seats": delivered,
        "retained_orders": retained.get("orders", []),
        "retained_seats": preserved_seats,
        "orders": [e["result"]["id"] for e in paid],
        "seat_ids": [e["result"]["id"] for e in bound],
        "automatic_refund": False,
        "deliveries": [
            {
                "step_id": e["step_id"],
                "seat_id": e["result"]["id"],
                "person_id": delivery_person(row["snapshot"], context, entries, e["step_id"]),
                "receipt_key": e.get("key"),
            }
            for e in bound
        ],
        "unknown_steps": unknown,
    }
