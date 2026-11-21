"""Trusted P5 personnel/template resolution for the existing onboarding planner."""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from core.errors import ApprovalError
from core.graph.onboarding import Employee, OnboardingFacts, PlanningRequest
from core.memory.organization import ensure_active_member, managed_departments_for

LOCAL = ZoneInfo("Asia/Shanghai")


async def _can_request_for(conn, subject, target):
    if target["person_id"] == subject.id:
        return subject.has_role("employee", "intern", "team_lead", "hr")
    if subject.has_role("hr"):
        return target["department_id"] in await managed_departments_for(conn, subject)
    if subject.has_role("team_lead"):
        requester = await ensure_active_member(conn, subject)
        if not requester or not requester["is_lead"]:
            return False
        return target["manager_id"] == subject.id or target["department_id"] in (
            await managed_departments_for(conn, subject)
        )
    return False


async def candidate_scope(conn, subject):
    """Shared directory admission; capabilities must not infer it from personnel.read."""
    member = await ensure_active_member(conn, subject)
    if not member:
        raise ApprovalError(403, "onboarding_org_membership_required")
    departments = await managed_departments_for(conn, subject)
    if subject.has_role("team_lead") and not subject.has_role("hr") and not member["is_lead"]:
        raise ApprovalError(403, "onboarding_lead_relationship_required")
    if subject.has_role("hr") and not departments:
        raise ApprovalError(403, "onboarding_department_scope_required")
    return member, departments if subject.has_role("hr", "team_lead") else []


async def visible_people(service, subject):
    async with service.connection() as conn:
        _member, departments = await candidate_scope(conn, subject)
        if subject.has_role("hr", "team_lead"):
            if subject.has_role("team_lead") and not subject.has_role("hr"):
                rows = await (
                    await conn.execute(
                        "SELECT h.person_id,h.display_name,h.username,h.job_role,"
                        "h.employment_start,"
                        "h.employment_end,h.status,h.version,h.confirmed_by,h.confirmed_at,"
                        "m.department_id,m.manager_id,t.repo_id,t.project_id,t.email_domain,"
                        "t.permission,t.version AS template_version FROM hr_personnel_records h "
                        "JOIN org_members m ON m.tenant=h.tenant AND m.id=h.person_id "
                        "LEFT JOIN onboarding_templates t ON t.tenant=h.tenant "
                        "AND t.department_id=m.department_id AND t.job_role=h.job_role "
                        "AND t.active "
                        "WHERE h.tenant=%s AND m.active AND h.status='confirmed' "
                        "AND (m.department_id=ANY(%s) OR m.manager_id=%s) "
                        "ORDER BY h.display_name,h.person_id",
                        (subject.tenant, departments, subject.id),
                    )
                ).fetchall()
            else:
                rows = await (
                    await conn.execute(
                        "SELECT h.person_id,h.display_name,h.username,h.job_role,"
                        "h.employment_start,"
                        "h.employment_end,h.status,h.version,h.confirmed_by,h.confirmed_at,"
                        "m.department_id,m.manager_id,t.repo_id,t.project_id,t.email_domain,"
                        "t.permission,t.version AS template_version FROM hr_personnel_records h "
                        "JOIN org_members m ON m.tenant=h.tenant AND m.id=h.person_id "
                        "LEFT JOIN onboarding_templates t ON t.tenant=h.tenant "
                        "AND t.department_id=m.department_id AND t.job_role=h.job_role "
                        "AND t.active "
                        "WHERE h.tenant=%s AND m.active AND h.status='confirmed' "
                        "AND m.department_id=ANY(%s) ORDER BY h.display_name,h.person_id",
                        (subject.tenant, departments),
                    )
                ).fetchall()
        else:
            rows = await (
                await conn.execute(
                    "SELECT h.person_id,h.display_name,h.username,h.job_role,h.employment_start,"
                    "h.employment_end,h.status,h.version,h.confirmed_by,h.confirmed_at,"
                    "m.department_id,m.manager_id,t.repo_id,t.project_id,t.email_domain,"
                    "t.permission,t.version AS template_version FROM hr_personnel_records h "
                    "JOIN org_members m ON m.tenant=h.tenant AND m.id=h.person_id "
                    "LEFT JOIN onboarding_templates t "
                    "ON t.tenant=h.tenant AND t.department_id=m.department_id "
                    "AND t.job_role=h.job_role AND t.active WHERE h.tenant=%s AND h.person_id=%s "
                    "AND m.active",
                    (subject.tenant, subject.id),
                )
            ).fetchall()
        return {"items": [dict(row) for row in rows]}


async def resolve_request(service, subject, request: PlanningRequest, *, correction_id=None):
    """Resolve selected IDs only against confirmed HR records.

    Legacy v1 planning remains readable/previewable. The P5 UI always supplies IDs; a
    free-text name is never treated as authority to create a new external identity.
    """
    targets = sorted(request.target_person_ids)
    if not targets:
        if request.auto_execute:
            raise ApprovalError(409, "onboarding_target_person_required")
        return request, None
    if len(set(targets)) != len(targets) or len(targets) > 10:
        raise ApprovalError(422, "onboarding_target_person_list_invalid")
    if len(targets) != 1:
        # One employee's progress cannot reveal another person's HR facts.
        # Historical roster plans keep their original frozen workflow.
        raise ApprovalError(409, "onboarding_one_person_per_request")
    if (
        request.facts.paid_item or request.facts.unit_price_cents is not None
    ) and not request.procurement:
        raise ApprovalError(409, "p7_procurement_required_for_paid_onboarding")
    async with service.connection() as conn:
        member = await ensure_active_member(conn, subject)
        if not member:
            raise ApprovalError(403, "onboarding_org_membership_required")
        original = None
        if correction_id:
            from core.graph.onboarding_continuation import source

            original = await source(conn, service.cipher, subject, correction_id)
            if (
                sorted(
                    r["person_id"]
                    for r in original["row"]["snapshot"]["onboarding_p5"]["hr_records"]
                )
                != targets
            ):
                raise ApprovalError(409, "correction_personnel_target_mismatch")
        records = await (
            await conn.execute(
                "SELECT h.*,m.department_id,m.manager_id,m.active AS member_active "
                "FROM hr_personnel_records h JOIN org_members m "
                "ON m.tenant=h.tenant AND m.id=h.person_id "
                "WHERE h.tenant=%s AND h.person_id=ANY(%s) ORDER BY h.person_id",
                (subject.tenant, targets),
            )
        ).fetchall()
        if len(records) != len(targets):
            raise ApprovalError(404, "onboarding_personnel_record_not_found")
        for record in records:
            if record["status"] != "confirmed" or not record["member_active"]:
                raise ApprovalError(409, "onboarding_hr_confirmation_required")
            if not await _can_request_for(conn, subject, record):
                raise ApprovalError(403, "onboarding_target_scope_forbidden")
            confirmer = service.current_subject(record["confirmed_by"], subject.tenant)
            if not confirmer or not confirmer.has_role("hr"):
                raise ApprovalError(409, "onboarding_hr_confirmation_revoked")
            if not await ensure_active_member(conn, confirmer):
                raise ApprovalError(409, "onboarding_hr_confirmation_revoked")
            if record["department_id"] not in await managed_departments_for(conn, confirmer):
                raise ApprovalError(409, "onboarding_hr_confirmation_revoked")
        if (
            len({r["department_id"] for r in records}) != 1
            or len({r["job_role"] for r in records}) != 1
        ):
            raise ApprovalError(409, "onboarding_batch_template_mismatch")
        department, role = records[0]["department_id"], records[0]["job_role"]
        if request.facts.department_id and request.facts.department_id != department:
            raise ApprovalError(403, "onboarding_department_is_server_resolved")
        template = await (
            await conn.execute(
                "SELECT * FROM onboarding_templates WHERE tenant=%s AND department_id=%s "
                "AND job_role=%s AND active",
                (subject.tenant, department, role),
            )
        ).fetchone()
        if not template:
            raise ApprovalError(409, "onboarding_template_pending_assignment")
        start = max(r["employment_start"] for r in records)
        end = min(r["employment_end"] for r in records)
        expected_fields = {
            "role": role,
            "start_date": start,
            "end_date": end,
            "email_domain": template["email_domain"],
            "repo_id": template["repo_id"],
            "project_id": template["project_id"],
            "permission": template["permission"],
        }
        for field, expected in expected_fields.items():
            value = getattr(request.facts, field)
            if field in request.facts.model_fields_set and value is not None and value != expected:
                raise ApprovalError(409, "onboarding_confirmed_fact_mismatch:" + field)
        if request.facts.quantity is not None and request.facts.quantity != len(records):
            raise ApprovalError(409, "onboarding_confirmed_fact_mismatch:quantity")
        if request.facts.employees:
            supplied = sorted((e.name, e.username.lower()) for e in request.facts.employees)
            confirmed = sorted((r["display_name"], r["username"].lower()) for r in records)
            if supplied != confirmed:
                raise ApprovalError(409, "onboarding_confirmed_fact_mismatch:employees")
        if end < start:
            raise ApprovalError(409, "onboarding_employment_dates_conflict")
        now = datetime.now(UTC)
        effective = datetime.combine(start, time(9, 0), LOCAL).astimezone(UTC)
        if effective > now + timedelta(days=365):
            raise ApprovalError(422, "onboarding_effective_date_too_far")
        expiry = datetime.combine(end, time(23, 59, 59), LOCAL).astimezone(UTC)
        if expiry <= max(effective, now):
            raise ApprovalError(409, "onboarding_temporary_access_expired")
        facts = OnboardingFacts(
            employees=[Employee(name=r["display_name"], username=r["username"]) for r in records],
            quantity=len(records),
            role=role,
            start_date=start,
            end_date=end,
            email_domain=template["email_domain"],
            repo_id=template["repo_id"],
            project_id=template["project_id"],
            permission=template["permission"],
            department_id=department,
        )
        await service.validate_request_facts(subject, facts.model_dump(mode="json"), conn=conn)
        email_owner = await (
            await conn.execute(
                "SELECT 1 FROM org_systems WHERE tenant=%s AND department_id=%s "
                "AND kind='email_domain' AND resource_id=%s",
                (subject.tenant, department, template["email_domain"]),
            )
        ).fetchone()
        if not email_owner:
            raise ApprovalError(409, "onboarding_email_domain_not_authorized")
        resource_versions = []
        for collection, resource_id in (
            ("repos", template["repo_id"]),
            ("projects", template["project_id"]),
        ):
            revision = await (
                await conn.execute(
                    "SELECT generation,version,deleted FROM mockcorp_resource_versions "
                    "WHERE tenant=%s AND collection=%s AND resource_id=%s",
                    (subject.tenant, collection, resource_id),
                )
            ).fetchone()
            if not revision or revision["deleted"] or revision["version"] < 1:
                raise ApprovalError(409, "onboarding_template_resource_version_unproven")
            resource_versions.append(
                dict(collection=collection, resource_id=resource_id, **revision)
            )
        usernames = [r["username"].lower() for r in records]
        existing = await (
            await conn.execute(
                "SELECT e.key,e.value FROM mockcorp_state s CROSS JOIN LATERAL "
                "jsonb_each(s.state->'users') e WHERE s.tenant=%s "
                "AND lower(e.value->>'username')=ANY(%s)",
                (subject.tenant, usernames),
            )
        ).fetchall()
        retained_users = set(original["proof"]["users"].values()) if original else set()
        if existing and {r["key"] for r in existing} != retained_users:
            raise ApprovalError(409, "onboarding_existing_identity_requires_reconciliation")
        linked = await (
            await conn.execute(
                "SELECT external_id FROM asset_account_links WHERE tenant=%s AND person_id=ANY(%s) "
                "AND system='identity' AND status!='retired'",
                (subject.tenant, targets),
            )
        ).fetchall()
        if linked and {r["external_id"] for r in linked} != retained_users:
            raise ApprovalError(409, "onboarding_existing_identity_requires_reconciliation")
        context = {
            "version": 1,
            "requester_id": subject.id,
            "department_id": department,
            "job_role": role,
            "template_version": template["version"],
            "resource_versions": resource_versions,
            "hr_records": [
                {
                    "person_id": r["person_id"],
                    "username": r["username"],
                    "version": r["version"],
                    "confirmed_by": r["confirmed_by"],
                    "confirmed_at": r["confirmed_at"].isoformat(),
                    "employment_start": r["employment_start"].isoformat(),
                    "employment_end": r["employment_end"].isoformat(),
                    "manager_id": r["manager_id"],
                }
                for r in records
            ],
            "effective_at": effective.isoformat(),
            "access_expires_at": expiry.isoformat(),
            "policy_version": "caseflow.onboarding.v1",
        }
        resolved = request.model_copy(update={"facts": facts, "target_person_ids": targets})
        if original and (original["outputs"] or original["row"]["snapshot"].get("procurement")):
            context["continuation"] = original["proof"]
        return resolved, context


async def write_personnel(service, subject, body):
    if not subject.has_role("hr"):
        raise ApprovalError(403, "hr_personnel_management_required")
    await service.require(subject, "organization.write")
    async with service.connection() as conn, conn.transaction():
        # There is no row to lock on first registration. Serialize that case
        # too, so two expected_version=0 writers cannot both publish version 1.
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            ("onboarding-personnel:" + subject.tenant + ":" + body.person_id,),
        )
        if not await ensure_active_member(conn, subject):
            raise ApprovalError(403, "onboarding_org_membership_required")
        departments = await managed_departments_for(conn, subject)
        member = await (
            await conn.execute(
                "SELECT department_id,active FROM org_members WHERE tenant=%s AND id=%s",
                (subject.tenant, body.person_id),
            )
        ).fetchone()
        if not member or not member["active"] or member["department_id"] not in departments:
            raise ApprovalError(403, "hr_personnel_target_scope_forbidden")
        prior = await (
            await conn.execute(
                "SELECT version FROM hr_personnel_records WHERE tenant=%s AND person_id=%s "
                "FOR UPDATE",
                (subject.tenant, body.person_id),
            )
        ).fetchone()
        version = prior["version"] if prior else 0
        if body.expected_version != version:
            raise ApprovalError(409, "hr_personnel_version_conflict")
        next_version = version + 1
        await conn.execute(
            "INSERT INTO hr_personnel_records(tenant,person_id,display_name,username,job_role,"
            "employment_start,employment_end,status,version,confirmed_by,confirmed_at,updated_at) "
            "VALUES(%s,%s,%s,%s,%s,%s,%s,'confirmed',%s,%s,now(),now()) "
            "ON CONFLICT(tenant,person_id) DO UPDATE SET display_name=EXCLUDED.display_name,"
            "username=EXCLUDED.username,job_role=EXCLUDED.job_role,"
            "employment_start=EXCLUDED.employment_start,employment_end=EXCLUDED.employment_end,"
            "status='confirmed',version=EXCLUDED.version,confirmed_by=EXCLUDED.confirmed_by,"
            "confirmed_at=EXCLUDED.confirmed_at,updated_at=now()",
            (
                subject.tenant,
                body.person_id,
                body.display_name,
                body.username.lower(),
                body.job_role,
                body.employment_start,
                body.employment_end,
                next_version,
                subject.id,
            ),
        )
        await service.audit.append(
            conn,
            subject.tenant,
            "user:" + subject.id,
            "hr.personnel.confirm",
            {
                "person_id": body.person_id,
                "version": next_version,
                "department_id": member["department_id"],
            },
        )
        return {"person_id": body.person_id, "version": next_version, "status": "confirmed"}


async def write_template(service, subject, body):
    if not subject.has_role("hr"):
        raise ApprovalError(403, "hr_template_management_required")
    await service.require(subject, "organization.write")
    async with service.connection() as conn, conn.transaction():
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (
                "onboarding-template:"
                + subject.tenant
                + ":"
                + body.department_id
                + ":"
                + body.job_role,
            ),
        )
        if not await ensure_active_member(conn, subject):
            raise ApprovalError(403, "onboarding_org_membership_required")
        departments = await managed_departments_for(conn, subject)
        if body.department_id not in departments:
            raise ApprovalError(403, "hr_template_scope_forbidden")
        await service.validate_request_facts(
            subject,
            {
                "department_id": body.department_id,
                "repo_id": body.repo_id,
                "project_id": body.project_id,
            },
            conn=conn,
        )
        domain = await (
            await conn.execute(
                "SELECT 1 FROM org_systems WHERE tenant=%s AND department_id=%s "
                "AND kind='email_domain' AND resource_id=%s",
                (subject.tenant, body.department_id, body.email_domain),
            )
        ).fetchone()
        if not domain:
            raise ApprovalError(403, "onboarding_email_domain_not_authorized")
        prior = await (
            await conn.execute(
                "SELECT version FROM onboarding_templates WHERE tenant=%s AND department_id=%s "
                "AND job_role=%s FOR UPDATE",
                (subject.tenant, body.department_id, body.job_role),
            )
        ).fetchone()
        version = prior["version"] if prior else 0
        if body.expected_version != version:
            raise ApprovalError(409, "onboarding_template_version_conflict")
        next_version = version + 1
        await conn.execute(
            "INSERT INTO onboarding_templates(tenant,department_id,job_role,repo_id,project_id,"
            "email_domain,permission,version,active,updated_by,updated_at) VALUES(%s,%s,%s,%s,%s,"
            "%s,%s,%s,true,%s,now()) ON CONFLICT(tenant,department_id,job_role) DO UPDATE SET "
            "repo_id=EXCLUDED.repo_id,project_id=EXCLUDED.project_id,email_domain=EXCLUDED.email_domain,"
            "permission=EXCLUDED.permission,version=EXCLUDED.version,active=true,"
            "updated_by=EXCLUDED.updated_by,updated_at=now()",
            (
                subject.tenant,
                body.department_id,
                body.job_role,
                body.repo_id,
                body.project_id,
                body.email_domain,
                body.permission,
                next_version,
                subject.id,
            ),
        )
        await service.audit.append(
            conn,
            subject.tenant,
            "user:" + subject.id,
            "hr.onboarding_template.update",
            {
                "department_id": body.department_id,
                "job_role": body.job_role,
                "version": next_version,
            },
        )
        return {
            "department_id": body.department_id,
            "job_role": body.job_role,
            "version": next_version,
        }


async def persist_effects(conn, row, context, plan, grant, *, service=None):
    """Record only identities/entitlements proved by this frozen run's receipts."""
    from apps.mockcorp.preview import SCHEMAS
    from psycopg.types.json import Jsonb

    from core.graph.contracts import Ref
    from core.graph.stages import event
    from core.tools.execution import idempotency_key
    from core.tools.preview_auth import digest

    if digest(row["snapshot"]) != row["plan_hash"]:
        raise ApprovalError(409, "approval_plan_changed")
    saved = await (
        await conn.execute("SELECT journal FROM execution_runs WHERE request_id=%s", (row["id"],))
    ).fetchone()
    entries = {e["step_id"]: e for e in (saved or {}).get("journal", {}).get("steps", [])}
    outputs = {
        sid: entry["result"]
        for sid, entry in entries.items()
        if entry.get("status") == "succeeded" and entry.get("result")
    }

    async def confirmed(step_id):
        entry = entries.get(step_id, {})
        if entry.get("status") != "succeeded":
            return None
        step = next(s for s in plan.steps if s.id == step_id)
        args = {
            k: outputs[v.step][v.field] if isinstance(v, Ref) else v
            for k, v in step.arguments.items()
        }
        args = SCHEMAS[step.operation].model_validate(args).model_dump(mode="json")
        receipt = await (
            await conn.execute(
                "SELECT fingerprint,status_code,response,created_at FROM mockcorp_receipts "
                "WHERE tenant=%s AND key=%s",
                (row["tenant"], entry.get("key")),
            )
        ).fetchone()
        if (
            not receipt
            or receipt["status_code"] != 201
            or receipt["fingerprint"] != digest({"operation": step.operation, "payload": args})
            or entry.get("key")
            != idempotency_key(row["tenant"], row["id"], row["plan_hash"], step, args)
            or receipt["response"].get("operation") != step.operation
            or receipt["response"].get("dry_run") is not False
            or receipt["response"].get("result", {}).get("id") != outputs.get(step_id, {}).get("id")
        ):
            raise ApprovalError(409, "onboarding_receipt_binding_invalid")
        return step, entry, receipt

    async with conn.transaction():
        original = None
        if context.get("continuation"):
            from core.graph.onboarding_continuation import source

            requester = (
                service.current_subject(row["requester"], row["tenant"]) if service else None
            )
            if not requester:
                raise ApprovalError(403, "onboarding_requester_membership_required")
            original = await source(
                conn,
                service.cipher,
                requester,
                context["continuation"]["correction_id"],
                result_id=row["id"],
            )
        for index, person in enumerate(context["hr_records"], 1):
            user_step_id = f"p{index}_user"
            created = await confirmed(user_step_id)
            if not created and original and user_step_id in original["outputs"]:
                created = (
                    next(s for s in original["plan"].steps if s.id == user_step_id),
                    original["entries"][user_step_id],
                    original["receipts"][user_step_id],
                )
            if not created:
                continue
            _, user_entry, user_receipt = created
            user_id = user_entry["result"]["id"]
            source = await (
                await conn.execute(
                    "SELECT state->'users'->%s AS value FROM mockcorp_state WHERE tenant=%s",
                    (user_id, row["tenant"]),
                )
            ).fetchone()
            if (
                not source
                or not source["value"]
                or source["value"]["username"] != person["username"]
                or not any(
                    d.get("id") == user_id
                    and d.get("before") is None
                    and (d.get("after") or {}).get("username") == person["username"]
                    for d in user_receipt["response"].get("diff", [])
                )
            ):
                raise ApprovalError(409, "onboarding_identity_receipt_unconfirmed")
            systems = [("identity", user_step_id)]
            if row["snapshot"].get("procurement"):
                systems.append(("money", user_step_id))
            for system, sid in (("code", f"p{index}_invite"), ("ticket", f"p{index}_ticket")):
                if await confirmed(sid):
                    systems.append((system, sid))
            for system, step_id in systems:
                prior = await (
                    await conn.execute(
                        "SELECT person_id,status FROM asset_account_links WHERE tenant=%s "
                        "AND system=%s AND external_id=%s",
                        (row["tenant"], system, user_id),
                    )
                ).fetchall()
                if prior and any(
                    m["person_id"] != person["person_id"] or m["status"] != "confirmed"
                    for m in prior
                ):
                    raise ApprovalError(409, "onboarding_identity_mapping_conflict")
                await conn.execute(
                    "INSERT INTO mockcorp_accounts(tenant,system,external_id,department_id,"
                    "identity_user_id,data,version) VALUES(%s,%s,%s,%s,%s,%s,1) "
                    "ON CONFLICT(tenant,system,external_id) DO NOTHING",
                    (
                        row["tenant"],
                        system,
                        user_id,
                        context["department_id"],
                        user_id,
                        Jsonb(
                            dict(
                                kind="personnel",
                                protected=False,
                                protection_reasons=[],
                                receive_eligible=True,
                                sessions=[],
                                sessions_complete=True,
                            )
                        ),
                    ),
                )
                await conn.execute(
                    "INSERT INTO asset_account_links(tenant,system,external_id,person_id,status,"
                    "version) VALUES(%s,%s,%s,%s,'confirmed',1) ON CONFLICT "
                    "(tenant,system,external_id,person_id) DO NOTHING",
                    (row["tenant"], system, user_id, person["person_id"]),
                )
                await event(
                    conn,
                    row,
                    "onboarding_mapping:" + system + ":" + user_step_id,
                    "identity_mapped",
                    step_id=step_id,
                    system=system,
                    person_id=person["person_id"],
                )
            invite = await confirmed(f"p{index}_invite")
            if invite:
                step, entry, receipt = invite
                await conn.execute(
                    "INSERT INTO onboarding_temporary_grants(tenant,request_id,person_id,"
                    "system,resource_id,external_account_id,operation,step_id,source_receipt_key,"
                    "authority_actor,policy_version,issued_at,expires_at) "
                    "VALUES(%s,%s,%s,'code',%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                    "ON CONFLICT(request_id,step_id,source_receipt_key) DO NOTHING",
                    (
                        row["tenant"],
                        row["id"],
                        person["person_id"],
                        step.arguments["repo_id"],
                        user_id,
                        step.operation,
                        step.id,
                        entry["key"],
                        grant.approved_by,
                        grant.policy_version,
                        receipt["created_at"],
                        datetime.fromisoformat(context["access_expires_at"]),
                    ),
                )
            if row["snapshot"].get("procurement"):
                for paid_step in plan.steps:
                    if paid_step.operation != "money.bind_seat":
                        continue
                    if paid_step.arguments.get("user_id") not in (Ref(step=user_step_id), user_id):
                        continue
                    confirmed_seat = await confirmed(paid_step.id)
                    if not confirmed_seat:
                        continue
                    step, entry, receipt = confirmed_seat
                    order_ref = step.arguments["order_id"]
                    order_id = (
                        outputs[order_ref.step][order_ref.field]
                        if isinstance(order_ref, Ref)
                        else order_ref
                    )
                    await conn.execute(
                        "INSERT INTO onboarding_temporary_grants(tenant,request_id,person_id,"
                        "system,resource_id,external_account_id,operation,step_id,source_receipt_key,"
                        "authority_actor,policy_version,issued_at,expires_at) "
                        "VALUES(%s,%s,%s,'money',%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                        "ON CONFLICT(request_id,step_id,source_receipt_key) DO NOTHING",
                        (
                            row["tenant"],
                            row["id"],
                            person["person_id"],
                            order_id,
                            user_id,
                            step.operation,
                            step.id,
                            entry["key"],
                            grant.approved_by,
                            grant.policy_version,
                            receipt["created_at"],
                            datetime.fromisoformat(context["access_expires_at"]),
                        ),
                    )
