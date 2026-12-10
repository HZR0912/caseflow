"""Deterministic department limits, duplicate checks and explicit lead exceptions."""

from core.errors import ApprovalError
from core.procurement.seat_capacity import refund_state


async def reasons(conn, tenant, department, lines):
    state = await (
        await conn.execute("SELECT state FROM mockcorp_state WHERE tenant=%s", (tenant,))
    ).fetchone()
    state = state["state"] if state else {"orders": {}, "seats": {}}
    owned = await (
        await conn.execute(
            "SELECT resource_id FROM mockcorp_asset_metadata WHERE tenant=%s "
            "AND system='money' AND department_id=%s AND data->>'subscription_status'='active' "
            "UNION SELECT r.response->'result'->>'id' AS resource_id FROM approval_requests a "
            "JOIN execution_runs e ON e.request_id=a.id CROSS JOIN LATERAL "
            "jsonb_array_elements(e.journal->'steps') j JOIN mockcorp_receipts r "
            "ON r.tenant=a.tenant AND r.key=j->>'key' WHERE a.tenant=%s "
            "AND a.snapshot->'procurement'->>'department_id'=%s AND r.status_code=201 "
            "AND j->>'operation'='money.create_order'",
            (tenant, department, tenant, department),
        )
    ).fetchall()
    ids = {r["resource_id"] for r in owned}
    staff = await (
        await conn.execute(
            "SELECT COUNT(*) AS n FROM org_members m JOIN hr_personnel_records h "
            "ON m.tenant=h.tenant AND m.id=h.person_id WHERE m.tenant=%s "
            "AND m.department_id=%s AND m.active AND h.status='confirmed' "
            "AND h.job_role='engineer' AND h.employment_start<=CURRENT_DATE "
            "AND h.employment_end>=CURRENT_DATE",
            (tenant, department),
        )
    ).fetchone()
    result = []
    for line in lines:
        if line.get("reuse_order_id"):
            continue
        orders = [
            o for o in state["orders"].values() if o["id"] in ids and o["item"] == line["item_id"]
        ]
        bought = 0
        for order in orders:
            refund = refund_state(order)
            # Preserve the legacy purchase-exception policy without releasing stock.
            if refund.legacy_frozen and order.get("refunded_cents"):
                continue
            bought += order["quantity"] - refund.refunded_count
        if bought:
            result.append("parallel_or_repeat_purchase:" + line["item_id"])
        if line["item_id"] == "design-seat" and bought + line["quantity"] > 3:
            result.append("design_team_limit_exception")
        if line["item_id"] == "code-seat" and bought + line["quantity"] > staff["n"]:
            result.append("code_staff_limit_exception")
    return result


async def check_duplicates(conn, tenant, assignments):
    state = await (
        await conn.execute(
            "SELECT state->'seats' AS seats FROM mockcorp_state WHERE tenant=%s", (tenant,)
        )
    ).fetchone()
    for item, people in assignments.items():
        identities = {p["identity_user_id"] for p in people}
        if any(
            s["active"] and s["item"] == item and s["user_id"] in identities
            for s in (state or {}).get("seats", {}).values()
        ):
            raise ApprovalError(409, "procurement_assignee_already_licensed")
