"""Receipt-backed projections and current person/license checks; no second executor."""

from datetime import UTC, datetime, timedelta

from core.errors import ApprovalError
from psycopg.types.json import Jsonb


async def verify_assignments(conn, row):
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
    for people in context.get("assignments", {}).values():
        for person in people:
            if not any(p.get("user_id") == person["identity_user_id"] for p in pending):
                continue
            current = await (
                await conn.execute(
                    "SELECT l.version FROM asset_account_links l JOIN mockcorp_accounts a "
                    "USING(tenant,system,external_id) JOIN org_members m ON m.tenant=l.tenant "
                    "AND m.id=l.person_id JOIN mockcorp_state s ON s.tenant=l.tenant WHERE "
                    "l.tenant=%s AND l.system='money' AND l.external_id=%s AND l.person_id=%s "
                    "AND l.status='confirmed' AND m.active AND m.department_id=%s AND "
                    "a.department_id=m.department_id AND a.identity_user_id=%s AND "
                    "a.data->>'kind'='personnel' AND a.data->>'protected'='false' AND "
                    "(s.state->'users'->a.identity_user_id->>'active')::boolean",
                    (
                        row["tenant"],
                        person["external_id"],
                        person["person_id"],
                        context["department_id"],
                        person["identity_user_id"],
                    ),
                )
            ).fetchone()
            if not current or current["version"] != person["link_version"]:
                raise ApprovalError(409, "procurement_assignee_authority_changed")
    for license in context.get("reused_licenses", []):
        if not any(p.get("order_id") == license["order_id"] for p in pending):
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
            or order.get("refunded_cents")
            or order["item"] != license["item_id"]
        ):
            raise ApprovalError(409, "procurement_reuse_license_changed")
        if not order.get("purchased_at") or datetime.fromisoformat(
            order["purchased_at"]
        ) + timedelta(days=365) <= datetime.now(UTC):
            raise ApprovalError(409, "procurement_reuse_license_expired_or_unknown")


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


def summary(row, journal):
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
    unknown = [e["step_id"] for e in entries if e.get("outcome_unknown")]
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
