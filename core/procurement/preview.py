"""Narrow procurement preview scope, independently checked by buyer and provider."""

from core.graph.contracts import Ref
from core.memory.organization import managed_departments_for
from core.tools.grant import GrantError


async def procurement_scope(conn, subject, plan, department):
    managed = await managed_departments_for(conn, subject)
    users, orders = set(), set()
    for step in plan.steps:
        if step.operation not in {"money.create_order", "money.bind_seat"}:
            raise GrantError(403, "preview_procurement_operation_forbidden")
        if step.operation != "money.bind_seat":
            continue
        user = step.arguments.get("user_id")
        if not isinstance(user, str):
            raise GrantError(403, "preview_scope_forbidden")
        rows = await (
            await conn.execute(
                "SELECT m.id FROM org_members m JOIN asset_account_links l "
                "ON l.tenant=m.tenant AND l.person_id=m.id JOIN mockcorp_accounts a "
                "ON a.tenant=l.tenant AND a.system=l.system AND a.external_id=l.external_id "
                "JOIN mockcorp_state s ON s.tenant=m.tenant "
                "WHERE m.tenant=%s AND m.active AND m.department_id=%s AND l.system='money' "
                "AND l.status='confirmed' AND a.identity_user_id=%s AND a.department_id=%s "
                "AND a.data->>'kind'='personnel' AND a.data->>'protected'='false' "
                "AND (s.state->'users'->a.identity_user_id->>'active')::boolean",
                (subject.tenant, department, user, department),
            )
        ).fetchall()
        if len(rows) != 1 or (
            rows[0]["id"] != subject.id
            and not (subject.has_role("team_lead", "hr") and department in managed)
        ):
            raise GrantError(403, "preview_scope_forbidden")
        users.add(user)
        order = step.arguments.get("order_id")
        if isinstance(order, Ref):
            continue
        row = await (
            await conn.execute(
                "SELECT 1 FROM mockcorp_asset_metadata WHERE tenant=%s AND system='money' "
                "AND resource_type='license' AND resource_id=%s AND department_id=%s "
                "AND data->>'cost_department_id'=%s AND data->>'currency'='CNY' "
                "AND data->>'subscription_status'='active'",
                (subject.tenant, order, department, department),
            )
        ).fetchone()
        if not row:
            raise GrantError(403, "preview_scope_forbidden")
        orders.add(order)
    return users, orders
