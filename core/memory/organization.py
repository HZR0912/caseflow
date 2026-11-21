"""Tenant relational directory. Organization relationships never grant API roles."""

from core.errors import ApprovalError


class OrganizationService:
    def __init__(self, memory):
        self.memory = memory
        self.approvals = memory.approvals

    async def put(self, subject, body):
        await self.memory.require(subject, "organization.write")
        async with (
            self.approvals.session("organization:" + subject.tenant) as (conn, _),
            conn.transaction(),
        ):
            # Same lock order as supplier writes and registry changes. Holding
            # it through commit prevents scope/qualification changes mid-effect.
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,24))", (subject.tenant,)
            )
            await conn.execute(
                "INSERT INTO org_versions VALUES (%s,0) ON CONFLICT DO NOTHING",
                (subject.tenant,),
            )
            row = await (
                await conn.execute(
                    "SELECT version FROM org_versions WHERE tenant=%s FOR UPDATE",
                    (subject.tenant,),
                )
            ).fetchone()
            if row["version"] != body.expected_version:
                raise ApprovalError(409, "organization_version_conflict")
            for table in ("org_systems", "org_members", "org_departments"):
                await conn.execute(f"DELETE FROM {table} WHERE tenant=%s", (subject.tenant,))
            for dept in body.departments:
                await conn.execute(
                    "INSERT INTO org_departments VALUES (%s,%s,%s,%s,%s)",
                    (subject.tenant, dept.id, dept.name, dept.parent_id, dept.active),
                )
            for member in body.members:
                await conn.execute(
                    "INSERT INTO org_members VALUES (%s,%s,%s,%s,%s,%s,%s)",
                    (
                        subject.tenant,
                        member.id,
                        member.department_id,
                        member.manager_id,
                        member.mentor_id,
                        member.is_lead,
                        member.active,
                    ),
                )
            for system in body.systems:
                await conn.execute(
                    "INSERT INTO org_systems VALUES (%s,%s,%s,%s,%s,%s)",
                    (
                        subject.tenant,
                        system.department_id,
                        system.kind,
                        system.resource_id,
                        system.owner_id,
                        system.is_default,
                    ),
                )
            await conn.execute(
                "UPDATE org_versions SET version=version+1 WHERE tenant=%s", (subject.tenant,)
            )
        return {"status": "saved", "version": body.expected_version + 1}

    async def get(self, subject):
        await self.memory.require(subject, "organization.read")
        async with self.approvals.session("organization:" + subject.tenant) as (conn, _):
            # F5：目录停用后，旧访问码不能再读取组织信息。
            await ensure_active_member(conn, subject)
            version = await (
                await conn.execute(
                    "SELECT version FROM org_versions WHERE tenant=%s", (subject.tenant,)
                )
            ).fetchone()
            result = {"version": version["version"] if version else 0}
            for key, table in (
                ("departments", "org_departments"),
                ("members", "org_members"),
                ("systems", "org_systems"),
            ):
                rows = await (
                    await conn.execute(f"SELECT * FROM {table} WHERE tenant=%s", (subject.tenant,))
                ).fetchall()
                result[key] = [{k: v for k, v in row.items() if k != "tenant"} for row in rows]
            return result

    async def context(self, subject, department_id=None):
        await self.memory.require(subject, "organization.read")
        async with self.approvals.session("organization:" + subject.tenant) as (conn, _):
            await ensure_active_member(conn, subject)
            member = await (
                await conn.execute(
                    "SELECT * FROM org_members WHERE tenant=%s AND id=%s AND active",
                    (subject.tenant, subject.id),
                )
            ).fetchone()
            dept = department_id or (member["department_id"] if member else None)
            version = await (
                await conn.execute(
                    "SELECT version FROM org_versions WHERE tenant=%s", (subject.tenant,)
                )
            ).fetchone()
            result = {
                "version": version["version"] if version else 0,
                "department_id": dept,
                "ancestors": [],
                "defaults": {},
                "sources": [],
                "mentor_id": None,
                "manager_chain": [],
            }
            if dept is None:
                return result
            # A visited path is an extra defence if data was changed outside the validated API.
            chain = await (
                await conn.execute(
                    "WITH RECURSIVE tree AS ("
                    "SELECT id,parent_id,name,active,0 AS depth,ARRAY[id] AS path "
                    "FROM org_departments "
                    "WHERE tenant=%s AND id=%s UNION ALL "
                    "SELECT d.id,d.parent_id,d.name,d.active,t.depth+1,t.path||d.id "
                    "FROM org_departments d JOIN tree t ON d.id=t.parent_id "
                    "WHERE d.tenant=%s AND NOT d.id=ANY(t.path) AND t.depth<99"
                    ") SELECT id,name,active,depth FROM tree ORDER BY depth",
                    (subject.tenant, dept, subject.tenant),
                )
            ).fetchall()
            if not chain or any(not d["active"] for d in chain):
                raise ApprovalError(409, "department_missing_or_inactive")
            result["ancestors"] = chain
            for department in chain:
                systems = await (
                    await conn.execute(
                        "SELECT s.kind,s.resource_id,s.owner_id FROM org_systems s "
                        "JOIN org_members m ON m.tenant=s.tenant AND m.id=s.owner_id "
                        "WHERE s.tenant=%s AND s.department_id=%s AND m.active AND s.is_default",
                        (subject.tenant, department["id"]),
                    )
                ).fetchall()
                for system in systems:
                    if system["kind"] not in result["defaults"]:
                        result["defaults"][system["kind"]] = system["resource_id"]
                        result["sources"].append(
                            {
                                "field": system["kind"],
                                "department_id": department["id"],
                                "owner_id": system["owner_id"],
                            }
                        )
                if not result["mentor_id"]:
                    lead = await (
                        await conn.execute(
                            "SELECT id FROM org_members WHERE tenant=%s AND department_id=%s "
                            "AND active AND is_lead",
                            (subject.tenant, department["id"]),
                        )
                    ).fetchone()
                    result["mentor_id"] = lead["id"] if lead else None
            if member:
                managers = await (
                    await conn.execute(
                        "WITH RECURSIVE chain AS ("
                        "SELECT id,manager_id,0 AS depth,ARRAY[id] AS path FROM org_members "
                        "WHERE tenant=%s AND id=%s AND active UNION ALL "
                        "SELECT m.id,m.manager_id,c.depth+1,c.path||m.id FROM org_members m "
                        "JOIN chain c ON m.id=c.manager_id WHERE m.tenant=%s AND m.active "
                        "AND NOT m.id=ANY(c.path) AND c.depth<99"
                        ") SELECT id FROM chain WHERE depth>0 ORDER BY depth",
                        (subject.tenant, subject.id, subject.tenant),
                    )
                ).fetchall()
                result["manager_chain"] = [row["id"] for row in managers]
                if member["department_id"] == dept and member["mentor_id"]:
                    mentor = await (
                        await conn.execute(
                            "SELECT id FROM org_members WHERE tenant=%s AND id=%s AND active",
                            (subject.tenant, member["mentor_id"]),
                        )
                    ).fetchone()
                    if mentor:
                        result["mentor_id"] = mentor["id"]
            return result


async def ensure_active_member(conn, subject) -> dict | None:
    """若组织目录中存在该人员记录且已停用（active=false），立即拒绝操作。

    目录里**没有**该人员记录时不在此处拦截：是否要求“必须有组织记录”属于申请资格
    校验（见 `ApprovalService.create` 的部门校验），而不是封禁语义。否则没有维护
    组织目录的租户会整条流程不可用，与“封禁立即生效”是两件事。
    """
    if not getattr(subject, "active", True):
        raise ApprovalError(403, "subject_inactive")
    row = await (
        await conn.execute(
            "SELECT * FROM org_members WHERE tenant=%s AND id=%s",
            (subject.tenant, subject.id),
        )
    ).fetchone()
    if row is not None and not row["active"]:
        raise ApprovalError(403, "subject_inactive")
    return row


async def managed_departments_for(conn, subject) -> list[str]:
    """主管被授权管理的部门集合：显式配置，或组织树中 active lead 的部门及其子部门。"""
    seeds: list[str] = list(getattr(subject, "managed_departments", ()) or ())
    department = getattr(subject, "department_id", None)
    if department and department not in seeds:
        seeds.append(department)
    member = await ensure_active_member(conn, subject)
    if (
        member
        and (member["is_lead"] or subject.has_role("hr", "finance", "security_admin"))
        and member["department_id"] not in seeds
    ):
        seeds.append(member["department_id"])
    if not seeds:
        return []
    rows = await (
        await conn.execute(
            "WITH RECURSIVE sub AS ("
            "SELECT id, 0 AS depth, ARRAY[id] AS path FROM org_departments "
            "WHERE tenant=%s AND id = ANY(%s) AND active "
            "UNION ALL "
            "SELECT d.id, s.depth+1, s.path||d.id FROM org_departments d "
            "JOIN sub s ON d.parent_id = s.id "
            "WHERE d.tenant=%s AND d.active AND NOT d.id = ANY(s.path) AND s.depth < 99"
            ") SELECT DISTINCT id FROM sub",
            (subject.tenant, seeds, subject.tenant),
        )
    ).fetchall()
    found = [row["id"] for row in rows]
    return found


async def subordinate_ids_for(conn, subject, managed_depts: list[str] | None = None) -> set[str]:
    """返回主管直线汇报链下属或所管辖部门内的成员 ID。"""
    depts = (
        managed_depts if managed_depts is not None else await managed_departments_for(conn, subject)
    )
    rows = await (
        await conn.execute(
            "WITH RECURSIVE reports AS ("
            "SELECT id, 0 AS depth, ARRAY[id] AS path FROM org_members "
            "WHERE tenant=%s AND manager_id=%s AND active "
            "UNION ALL "
            "SELECT m.id, r.depth+1, r.path||m.id FROM org_members m "
            "JOIN reports r ON m.manager_id = r.id "
            "WHERE m.tenant=%s AND m.active AND NOT m.id = ANY(r.path) AND r.depth < 99"
            ") SELECT id FROM reports",
            (subject.tenant, subject.id, subject.tenant),
        )
    ).fetchall()
    result = {row["id"] for row in rows}
    if depts:
        dept_members = await (
            await conn.execute(
                "SELECT id FROM org_members WHERE tenant=%s AND department_id = ANY(%s)",
                (subject.tenant, depts),
            )
        ).fetchall()
        result.update(row["id"] for row in dept_members)
    return result


async def is_mentor_only_for(
    conn, subject, requester_id: str, target_department: str | None, managed_depts: list[str]
) -> bool:
    """判断当前审批人是否仅仅是申请人的导师（mentor），而并非其部门主管或直线经理。"""
    req_member = await (
        await conn.execute(
            "SELECT * FROM org_members WHERE tenant=%s AND id=%s",
            (subject.tenant, requester_id),
        )
    ).fetchone()
    if not req_member or req_member.get("mentor_id") != subject.id:
        return False
    if req_member.get("manager_id") == subject.id:
        return False
    dept = target_department or req_member.get("department_id")
    return not (dept and dept in managed_depts)


async def resolve_request_department(conn, tenant: str, row: dict) -> str | None:
    """解析申请归属部门：优先快照 facts，其次 memory_context，最后回退申请人所属部门。"""
    snapshot = row.get("snapshot") or {}
    facts = snapshot.get("facts") or {}
    if facts.get("department_id"):
        return facts["department_id"]
    org_ctx = (snapshot.get("memory_context") or {}).get("organization") or {}
    if org_ctx.get("department_id"):
        return org_ctx["department_id"]
    member = await (
        await conn.execute(
            "SELECT department_id FROM org_members WHERE tenant=%s AND id=%s",
            (tenant, row["requester"]),
        )
    ).fetchone()
    return member["department_id"] if member else None


async def has_qualified_leader(
    conn,
    tenant: str,
    department_id: str | None,
    requester_id: str,
    *,
    candidates: list[dict] | None = None,
    amount_cents: int = 0,
    threshold_cents: int = 500000,
    business_type: str = "onboarding",
) -> bool:
    """是否存在“真能批准这份计划”的在职人员，而不只是组织树里有人标了 is_lead。

    与旧实现的区别：
    - 部门必须真实存在且 active；未知/空部门不能再当成“有人可批”；
    - 候选人必须在职且不是申请人本人；
    - 传入 `candidates`（来自服务端凭证的角色/能力/额度）时，高额采购还要求
      有人具备高额审批能力且额度足够——`security_admin` 或 `hr` 的 is_lead
      不能替代财务权限，否则“待指派”会被静默绕过。
    """
    if not department_id:
        return False
    dept_row = await (
        await conn.execute(
            "SELECT 1 FROM org_departments WHERE tenant=%s AND id=%s AND active",
            (tenant, department_id),
        )
    ).fetchone()
    if not dept_row:
        return False
    rows = await (
        await conn.execute(
            "WITH RECURSIVE tree AS ("
            "SELECT id, parent_id, active, 0 AS depth, ARRAY[id] AS path "
            "FROM org_departments WHERE tenant=%s AND id=%s "
            "UNION ALL "
            "SELECT d.id, d.parent_id, d.active, t.depth+1, t.path||d.id "
            "FROM org_departments d JOIN tree t ON d.id = t.parent_id "
            "WHERE d.tenant=%s AND NOT d.id = ANY(t.path) AND t.depth < 99"
            ") "
            "SELECT m.id FROM tree t JOIN org_members m "
            "ON m.tenant=%s AND m.department_id = t.id "
            "WHERE t.active AND m.active AND m.is_lead AND m.id != %s",
            (tenant, department_id, tenant, tenant, requester_id),
        )
    ).fetchall()
    if not rows:
        return False
    if candidates is None:
        return True
    high_amount = amount_cents > 0 and amount_cents >= threshold_cents
    need_finance = high_amount
    leaders = {row["id"] for row in rows}
    for candidate in candidates:
        if (
            candidate.get("tenant") != tenant
            or candidate.get("id") == requester_id
            or not candidate.get("active", True)
        ):
            continue
        roles = set(candidate.get("roles") or ())
        if candidate.get("role"):
            roles.add(candidate["role"])
        # The technical/admin role is an inspection and compatibility role.  It
        # must never make an otherwise unassigned approval look routable; only
        # an actual business approver (lead/finance with the required scope)
        # can satisfy this check.
        member = await (
            await conn.execute(
                "SELECT active FROM org_members WHERE tenant=%s AND id=%s",
                (tenant, candidate.get("id")),
            )
        ).fetchone()
        if not member or not member["active"]:
            continue
        if candidate.get("id") not in leaders and "finance" not in roles:
            continue
        if not need_finance:
            if "team_lead" in roles and candidate.get("id") in leaders:
                return True
            continue
        capabilities = set(candidate.get("capabilities") or ())
        limit = candidate.get("approval_limit_cents")
        if (
            "finance" in roles
            and "procurement.approve_high_amount" in capabilities
            and isinstance(limit, int)
            and limit >= amount_cents
        ):
            return True
    return False


async def has_qualified_lead_for(
    conn, tenant: str, department_id: str | None, requester_id: str
) -> bool:
    """兼容旧调用点：只判断是否存在合格业务主管（不校验高额财务能力）。"""
    return await has_qualified_leader(conn, tenant, department_id, requester_id)
