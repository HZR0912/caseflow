"""Current organization authority for the business gate of a standalone purchase."""


def uses_manager_routing(row):
    snapshot = row.get("snapshot") or {}
    purchase = snapshot.get("procurement") or {}
    return (
        row.get("workflow_version") == 2
        and bool(purchase)
        and not (snapshot.get("onboarding_p5") or purchase.get("refund"))
    )


async def can_confirm_purchase(service, conn, row, subject, member, department):
    if not member or not member["is_lead"] or not subject.has_role("team_lead"):
        return False
    if subject.id == row["requester"]:
        return False
    requester = await (
        await conn.execute(
            "SELECT m.manager_id, m.is_lead FROM org_members m "
            "JOIN org_departments d ON (d.tenant, d.id) = (m.tenant, m.department_id) "
            "WHERE m.tenant=%s AND m.id=%s AND m.department_id=%s AND m.active AND d.active",
            (row["tenant"], row["requester"], department),
        )
    ).fetchone()
    if not requester:
        return False
    actor = service.current_subject(row["requester"], row["tenant"])
    if not actor or not actor.active:
        return False
    needs_explicit_manager = requester["is_lead"] or actor.has_role("team_lead", "hr", "finance")
    same_department = member["department_id"] == department
    if requester["manager_id"] is not None:
        return requester["manager_id"] == subject.id and (same_department or needs_explicit_manager)
    # Legacy ordinary employees may have a department lead but no manager link.
    return same_department and not needs_explicit_manager
