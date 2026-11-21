"""Directory and policy checks shared by issuer and independent supplier reader."""

from core.access_lifecycle.scopes import PROVEN_SCOPE
from core.assets.contracts import SYSTEMS, InventoryScope, SystemScope
from core.errors import ApprovalError
from core.memory.organization import ensure_active_member, managed_departments_for
from core.policy.opa_client import PolicyContext, PolicyQuery, PolicyResource
from core.tools.grant import GrantError
from core.tools.preview_auth import digest


async def authorize(conn, policy, subject, person_id, *, action="inventory.read", system=None):
    try:
        member = await ensure_active_member(conn, subject)
    except ApprovalError as exc:
        raise GrantError(403, "inventory_subject_inactive") from exc
    if not member:
        raise GrantError(403, "inventory_scope_forbidden")
    target = await (
        await conn.execute(
            "SELECT m.id,m.department_id FROM org_members m JOIN org_departments d "
            "ON d.tenant=m.tenant AND d.id=m.department_id "
            "WHERE m.tenant=%s AND m.id=%s AND d.active",
            (subject.tenant, person_id),
        )
    ).fetchone()
    if not target:
        raise GrantError(403, "inventory_scope_forbidden")
    managed = await managed_departments_for(conn, subject)
    # A department match alone does not give an employee access to a colleague.
    if target["department_id"] not in managed or (
        person_id != subject.id
        and not subject.has_role("team_lead", "hr", "finance", "security_admin", "admin")
    ):
        raise GrantError(403, "inventory_scope_forbidden")
    ctx = PolicyContext(
        target_id=person_id,
        requester_id=subject.id,
        target_department=target["department_id"],
        managed_departments=managed,
        inventory_system=system,
    )
    result = await policy.authorize(
        PolicyQuery(
            subject=subject,
            action=action,
            resource=PolicyResource(
                type="asset_inventory", id=person_id, department_id=target["department_id"]
            ),
            context=ctx,
        )
    )
    if result.degraded:
        raise GrantError(503, "inventory_policy_unavailable")
    return target, result.allow


async def checked_scope(conn, policy, subject, person_id):
    target, allowed = await authorize(conn, policy, subject, person_id)
    if not allowed:
        raise GrantError(403, "inventory_policy_denied")
    version = await (
        await conn.execute(
            "SELECT version FROM org_versions WHERE tenant=%s",
            (subject.tenant,),
        )
    ).fetchone()
    systems = {}
    for system in SYSTEMS:
        _, allowed = await authorize(conn, policy, subject, person_id, system=system)
        accounts = await (
            await conn.execute(
                "SELECT a.external_id,a.identity_user_id,a.department_id,a.data,a.version,"
                "l.status,l.version AS link_version, (SELECT count(*) FROM asset_account_links x "
                "WHERE x.tenant=a.tenant AND x.system=a.system AND x.external_id=a.external_id "
                "AND x.status!='retired') AS claims "
                "FROM asset_account_links l JOIN mockcorp_accounts a "
                "USING(tenant,system,external_id) WHERE l.tenant=%s AND l.system=%s "
                "AND l.person_id=%s AND l.status!='retired' ORDER BY a.external_id LIMIT 101",
                (subject.tenant, system, person_id),
            )
        ).fetchall()
        if len(accounts) > 100:
            raise GrantError(409, "inventory_account_budget_exceeded")
        conflict = any(
            a["claims"] != 1
            or a["status"] != "confirmed"
            or a["department_id"] != target["department_id"]
            for a in accounts
        )
        coverage = await (
            await conn.execute(
                "SELECT status,version FROM asset_mapping_coverage "
                "WHERE tenant=%s AND person_id=%s AND system=%s",
                (subject.tenant, person_id, system),
            )
        ).fetchone()
        confirmed_none = bool(coverage and coverage["status"] == "confirmed_none")
        conflict = conflict or (confirmed_none and bool(accounts))
        resources = await (
            await conn.execute(
                "SELECT resource_id FROM org_systems WHERE tenant=%s AND department_id=%s "
                "AND kind=%s ORDER BY resource_id LIMIT 1001",
                (
                    subject.tenant,
                    target["department_id"],
                    "repo_id"
                    if system == "code"
                    else "project_id"
                    if system == "ticket"
                    else "none",
                ),
            )
        ).fetchall()
        if len(resources) > 1000:
            raise GrantError(409, "inventory_scope_budget_exceeded")
        # Money licenses are explicitly assigned to a department, never inferred
        # from a globally visible balance or a matching human name.
        if system == "money":
            resources = await (
                await conn.execute(
                    "SELECT resource_id FROM mockcorp_asset_metadata WHERE tenant=%s "
                    "AND system='money' AND department_id=%s ORDER BY resource_id LIMIT 1001",
                    (subject.tenant, target["department_id"]),
                )
            ).fetchall()
            if len(resources) > 1000:
                raise GrantError(409, "inventory_scope_budget_exceeded")
        # A completed role transfer carries only its frozen, actually inventoried
        # parents forward. Reassignment/deletion/recreation invalidates this scope.
        retained = await (
            await conn.execute(
                "SELECT s.resource_id FROM personnel_resource_scopes s "
                "JOIN approval_requests a ON a.id=s.source_request_id AND a.tenant=s.tenant "
                "JOIN mockcorp_resource_versions v ON v.tenant=s.tenant AND "
                "v.resource_id=s.resource_id "
                "AND v.collection=CASE s.system WHEN 'code' THEN 'repos' WHEN "
                "'ticket' THEN 'projects' ELSE 'orders' END "
                "WHERE s.tenant=%s AND s.person_id=%s AND s.system=%s AND " + PROVEN_SCOPE + " "
                "AND NOT v.deleted AND v.generation=s.generation AND (EXISTS (SELECT "
                "1 FROM org_systems o "
                "WHERE o.tenant=s.tenant AND o.resource_id=s.resource_id AND "
                "o.department_id=s.department_id "
                "AND o.kind=CASE s.system WHEN 'code' THEN 'repo_id' ELSE 'project_id' END) "
                "OR (s.system='money' AND EXISTS(SELECT 1 FROM mockcorp_asset_metadata m "
                "WHERE m.tenant=s.tenant AND m.system='money' AND "
                "m.resource_id=s.resource_id AND m.department_id=s.department_id)))",
                (subject.tenant, person_id, system),
            )
        ).fetchall()
        resources = [
            {"resource_id": rid} for rid in sorted({r["resource_id"] for r in resources + retained})
        ]
        systems[system] = SystemScope(
            allowed=allowed,
            mapping_status="conflicting_mapping"
            if conflict
            else "confirmed"
            if accounts
            else "confirmed_none"
            if confirmed_none
            else "missing_mapping",
            coverage_version=coverage["version"] if coverage else 0,
            accounts=[dict(a) for a in accounts] if allowed else [],
            resource_ids=[r["resource_id"] for r in resources] if allowed else [],
        )
    _, financial = await authorize(conn, policy, subject, person_id, action="inventory.finance")
    return InventoryScope(
        tenant=subject.tenant,
        person_id=person_id,
        department_id=target["department_id"],
        subject_digest=digest(subject.model_dump(mode="json")),
        organization_version=version["version"] if version else 0,
        financial_feedback=financial,
        systems=systems,
    )
