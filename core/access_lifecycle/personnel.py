"""Personnel business intake and scheduling over the existing P4/P2 executor."""

from datetime import UTC, datetime
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5

from psycopg.types.json import Jsonb

from core.access_lifecycle.contracts import CaseWrite, LifecycleRequest, LifecycleScope
from core.access_lifecycle.personnel_contracts import PersonnelIntake
from core.assets.accounts import qualified_account
from core.assets.contracts import InventoryRequest
from core.assets.registry import lock
from core.errors import ApprovalError
from core.memory.organization import ensure_active_member, managed_departments_for
from core.policy.opa_client import PolicyContext, PolicyQuery, PolicyResource
from core.tools.grant import GrantError
from core.tools.preview_auth import digest


def stable_id(value):
    return str(uuid5(NAMESPACE_URL, "caseflow:personnel:" + value))


async def route_intake(service, subject, request):
    """Route text to typed intake without interpreting names as directory authority."""
    from core.guardrails.intent import RuleIntentClassifier

    text = request.conversation_text
    intent = RuleIntentClassifier().classify(text)
    if intent.intent == "policy_query":
        return None
    transfer = any(word in text for word in ("转岗", "调岗", "岗位变更"))
    departure = any(word in text for word in ("离职", "辞职", "解除劳动合同", "终止雇佣"))
    if transfer and departure:
        raise ApprovalError(422, "personnel_business_type_conflict")
    mode = (
        "role_change"
        if transfer
        else "offboarding"
        if intent.intent == "offboard_employee" and intent.route == "route"
        else None
    )
    if mode is None:
        return None
    ids = request.target_person_ids
    if len(ids) > 1:
        raise ApprovalError(422, "personnel_intake_requires_one_person")
    # A name in free text never supplies an employee ID, department or resource ID.
    person_id = ids[0] if ids else subject.id
    async with service.connection() as conn:
        member = await target(conn, subject, person_id)
        await permit(conn, service, subject, member, "personnel.request")
    return {
        "status": "personnel_intake_required",
        "business_type": mode,
        "target_person_id": person_id,
        "department_id": member["department_id"],
        "next_url": "/approvals#personnel",
        "submitted": False,
        "draft": {"text": text},
        "confirmation_required": True,
        "required_fields": ["target_person_id", "proposed_effective_at"]
        + (
            ["target_department_id", "target_job_role"]
            if mode == "role_change"
            else ["departure_type"]
        ),
    }


async def event(conn, row, key, status, actor, **summary):
    # Allocate IDs after the per-request commit fence, as workflow_events does.
    async with conn.transaction():
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            ("personnel-events:" + str(row["id"]),),
        )
        await conn.execute(
            "INSERT INTO personnel_events(request_id,event_key,status,actor,summary) "
            "VALUES(%s,%s,%s,%s,%s) ON CONFLICT(request_id,event_key) DO NOTHING",
            (row["id"], key, status, actor, Jsonb(summary)),
        )


async def target(conn, subject, person_id):
    await ensure_active_member(conn, subject)
    member = await (
        await conn.execute(
            "SELECT m.* FROM org_members m JOIN org_departments d "
            "ON d.tenant=m.tenant AND d.id=m.department_id "
            "WHERE m.tenant=%s AND m.id=%s AND d.active",
            (subject.tenant, person_id),
        )
    ).fetchone()
    if not member:
        raise ApprovalError(403, "personnel_target_outside_scope")
    return member


async def permit(conn, service, subject, member, action):
    await ensure_active_member(conn, subject)
    departments = await managed_departments_for(conn, subject)
    if member["id"] != subject.id and member["department_id"] not in departments:
        raise ApprovalError(403, "personnel_department_forbidden")
    decision = await service.policy.authorize(
        PolicyQuery(
            subject=subject,
            action=action,
            resource=PolicyResource(
                type="personnel", id=member["id"], department_id=member["department_id"]
            ),
            context=PolicyContext(
                target_id=member["id"],
                target_department=member["department_id"],
                requester_id=subject.id,
                managed_departments=departments,
            ),
        )
    )
    if decision.degraded:
        raise ApprovalError(503, "personnel_policy_unavailable")
    if not decision.allow:
        raise ApprovalError(403, "personnel_policy_denied")


async def load(conn, subject, request_id, *, for_update=False):
    if for_update:
        key = int.from_bytes(sha256(("personnel:" + request_id).encode()).digest()[:8], signed=True)
        locked = await (
            await conn.execute("SELECT pg_try_advisory_xact_lock(%s) AS locked", (key,))
        ).fetchone()
        if not locked["locked"]:
            raise ApprovalError(409, "personnel_busy_retry")
    row = await (
        await conn.execute(
            "SELECT * FROM personnel_requests WHERE tenant=%s AND id=%s"
            + (" FOR UPDATE" if for_update else ""),
            (subject.tenant, request_id),
        )
    ).fetchone()
    if not row:
        raise ApprovalError(404, "personnel_request_not_found")
    return row


def expected(row, version):
    if (
        row["version"] != version
        or row["execution_id"]
        or row["status"] in {"completed", "superseded", "cancelled"}
    ):
        raise ApprovalError(409, "personnel_version_changed_or_execution_started")


def confirmed_status(mode, status):
    expected_status = {"offboarding": "confirmed_departing", "role_change": "confirmed_active"}
    if mode in expected_status and status != expected_status[mode]:
        raise ApprovalError(409, "personnel_hr_status_conflicts_with_mode")


async def create(
    service, subject, body: PersonnelIntake, operation_id, *, correction_id=None, confirmation=None
):
    if operation_id.startswith("p8c:"):
        raise ApprovalError(409, "creation_key_reserved")
    if correction_id:
        operation_id = "p8c:" + operation_id
    request_id = stable_id(subject.tenant + ":" + subject.id + ":" + operation_id)
    facts = body.model_dump(mode="json")
    async with service.connection() as conn, conn.transaction():
        member = await target(conn, subject, body.target_person_id)
        await permit(conn, service, subject, member, "personnel.request")
        if (
            confirmation
            and not await (
                await conn.execute(
                    "SELECT 1 FROM personnel_requests WHERE id=%s",
                    (request_id,),
                )
            ).fetchone()
        ):
            from core.access_lifecycle.intake_preview import verify

            await verify(conn, service, subject, body, confirmation)
        parent_execution_id = None
        if correction_id:
            from core.graph.corrections import bind_submission, personnel_source

            parent_execution_id = await personnel_source(
                conn, service, subject, correction_id, body
            )

            await bind_submission(
                conn,
                service,
                subject,
                correction_id,
                "personnel",
                body.business_type,
                request_id,
                digest(facts),
            )
        if not member["active"]:
            raise ApprovalError(409, "personnel_target_inactive")
        if body.business_type == "role_change":
            exists = await (
                await conn.execute(
                    "SELECT 1 FROM org_departments WHERE tenant=%s AND id=%s AND active",
                    (subject.tenant, body.target_department_id),
                )
            ).fetchone()
            if not exists:
                raise ApprovalError(403, "personnel_destination_unknown")
        inserted = await (
            await conn.execute(
                "INSERT INTO personnel_requests(id,tenant,requester,person_id,department_id,"
                "mode,facts,parent_execution_id) "
                "VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(id) DO NOTHING RETURNING id",
                (
                    request_id,
                    subject.tenant,
                    subject.id,
                    member["id"],
                    member["department_id"],
                    body.business_type,
                    Jsonb(facts),
                    parent_execution_id,
                ),
            )
        ).fetchone()
        row = await load(conn, subject, request_id, for_update=True)
        if row["facts"] != facts:
            raise ApprovalError(409, "personnel_idempotency_conflict")
        await event(conn, row, "submitted", "waiting_hr", subject.id)
        if inserted:
            if correction_id:
                from core.graph.corrections import complete_submission

                await complete_submission(
                    conn, service, subject, correction_id, request_id, digest(facts)
                )
            await service.audit.append(
                conn,
                subject.tenant,
                "user:" + subject.id,
                "personnel.submitted",
                {"personnel_id": request_id, "mode": body.business_type},
            )
    return await get(service, subject, request_id)


async def replan(service, subject, request_id, version):
    async with service.connection() as conn, conn.transaction():
        row = await load(conn, subject, request_id, for_update=True)
        if row["mode"] != "role_change" or row["version"] != version or not row["execution_id"]:
            raise ApprovalError(409, "personnel_replan_stopped_execution_required")
        member = await target(conn, subject, row["person_id"])
        await permit(conn, service, subject, member, "personnel.hr_confirm")
        if await (
            await conn.execute(
                "SELECT 1 FROM workspace_corrections WHERE tenant=%s AND "
                "((source_kind='personnel' AND source_id=%s) OR "
                "(source_kind='approval' AND source_id=%s))",
                (subject.tenant, request_id, row["execution_id"]),
            )
        ).fetchone():
            raise ApprovalError(409, "personnel_correction_already_requested")
        source = await service.row(conn, row["execution_id"], subject)
        if source["status"] not in {"blocked", "rejected", "cancelled", "expired"}:
            raise ApprovalError(409, "lifecycle_source_still_running")
        recovery = await (
            await conn.execute(
                "SELECT r.execution_id,a.status FROM personnel_recoveries r "
                "LEFT JOIN approval_requests a ON a.id=r.execution_id WHERE r.personnel_id=%s",
                (request_id,),
            )
        ).fetchone()
        if (
            recovery
            and recovery["execution_id"]
            and recovery["status"] not in {"blocked", "cancelled", "expired", "rejected"}
        ):
            raise ApprovalError(409, "personnel_recovery_already_created")
        new_id = stable_id("replan:" + row["execution_id"])
        await conn.execute(
            "INSERT INTO personnel_requests(id,tenant,requester,person_id,department_id,mode,"
            "facts,parent_execution_id) "
            "VALUES(%s,%s,%s,%s,%s,'role_change',%s,%s) ON CONFLICT(id) DO NOTHING",
            (
                new_id,
                row["tenant"],
                row["requester"],
                row["person_id"],
                row["department_id"],
                Jsonb(row["facts"]),
                row["execution_id"],
            ),
        )
        await conn.execute(
            "UPDATE personnel_requests SET status='superseded',updated_at=now() WHERE id=%s",
            (request_id,),
        )
        await event(
            conn, row, "replan:" + new_id, "superseded", subject.id, next_personnel_id=new_id
        )
    return await get(service, subject, new_id)


async def confirm(service, subject, request_id, body):
    async with service.connection() as conn, conn.transaction():
        row = await load(conn, subject, request_id, for_update=True)
        expected(row, body.expected_version)
        member = await target(conn, subject, row["person_id"])
        await permit(conn, service, subject, member, "personnel.hr_confirm")
        confirmed_status(row["mode"], body.employment_status)
        if member["department_id"] != row["department_id"] or not member["active"]:
            raise ApprovalError(409, "personnel_directory_changed")
        confirmation = {
            **body.model_dump(mode="json", exclude={"expected_version"}),
            "actor": subject.id,
            "subject_digest": digest(subject.model_dump(mode="json")),
            "person": dict(member),
        }
        await conn.execute(
            "UPDATE personnel_requests SET hr_confirmation=%s,status='queued',version=version+1,"
            "preparation=NULL,reason=NULL,due_at=now(),updated_at=now() WHERE id=%s",
            (Jsonb(confirmation), request_id),
        )
        await conn.execute("DELETE FROM personnel_acceptances WHERE request_id=%s", (request_id,))
        await event(conn, row, "hr:" + str(row["version"]), "hr_confirmed", subject.id)
    return await get(service, subject, request_id)


async def assign(service, subject, request_id, body):
    async with service.connection() as conn, conn.transaction():
        await lock(conn, subject.tenant)
        row = await load(conn, subject, request_id, for_update=True)
        expected(row, body.expected_version)
        member = await target(conn, subject, row["person_id"])
        await permit(conn, service, subject, member, "personnel.assign")
        prep = row["preparation"]
        if not prep or "snapshot_id" not in prep:
            raise ApprovalError(409, "personnel_inventory_required")
        needed = set(prep["required_recipients"])
        if {r.key() for r in body.recipients} != needed:
            raise ApprovalError(409, "personnel_all_handover_recipients_required")
        recipients = []
        for recipient in body.recipients:
            account = await qualified_account(
                conn,
                subject.tenant,
                recipient.system,
                recipient.account_id,
                row["department_id"],
                receiver=True,
                lock=True,
            )
            if account["person_id"] == row["person_id"]:
                raise ApprovalError(409, "personnel_recipient_is_target")
            recipients.append({**recipient.model_dump(), "person_id": account["person_id"]})
        prep = {**prep, "recipients": recipients}
        prep.pop("manager_review", None)
        prep.pop("source_review", None)
        prep.pop("destination_review", None)
        await conn.execute("DELETE FROM personnel_acceptances WHERE request_id=%s", (request_id,))
        await conn.execute(
            "UPDATE personnel_requests SET preparation=%s,version=version+1,status=%s,"
            "reason=NULL,due_at=now(),updated_at=now() WHERE id=%s",
            (Jsonb(prep), "waiting_receivers" if needed else "waiting_handover_review", request_id),
        )
        await event(conn, row, "assign:" + str(row["version"]), "waiting_receivers", subject.id)
    return await get(service, subject, request_id)


async def accept(service, subject, request_id, body):
    async with service.connection() as conn, conn.transaction():
        await lock(conn, subject.tenant)
        row = await load(conn, subject, request_id, for_update=True)
        expected(row, body.expected_version)
        await ensure_active_member(conn, subject)
        recipient = next(
            (
                r
                for r in (row["preparation"] or {}).get("recipients", [])
                if r["system"] + "/" + r["resource_id"] == body.resource_key
                and r["account_id"] == body.account_id
            ),
            None,
        )
        if not recipient:
            raise ApprovalError(403, "personnel_recipient_not_assigned")
        account = await qualified_account(
            conn,
            subject.tenant,
            recipient["system"],
            body.account_id,
            row["department_id"],
            receiver=True,
            lock=True,
        )
        if account["person_id"] != subject.id or subject.id != recipient["person_id"]:
            raise ApprovalError(403, "personnel_acceptance_requires_actual_recipient")
        await conn.execute(
            "INSERT INTO personnel_acceptances(request_id,resource_key,account_id,person_id,"
            "evidence) "
            "VALUES(%s,%s,%s,%s,%s) ON CONFLICT(request_id,resource_key) DO NOTHING",
            (request_id, body.resource_key, body.account_id, subject.id, Jsonb(dict(account))),
        )
        rows = await (
            await conn.execute(
                "SELECT resource_key FROM personnel_acceptances WHERE request_id=%s", (request_id,)
            )
        ).fetchall()
        if {r["resource_key"] for r in rows} == set(row["preparation"]["required_recipients"]):
            await conn.execute(
                "UPDATE personnel_requests SET status='waiting_handover_review',"
                "due_at=now(),updated_at=now() "
                "WHERE id=%s",
                (request_id,),
            )
        await event(
            conn,
            row,
            "accepted:" + str(row["version"]) + ":" + body.resource_key,
            "recipient_accepted",
            subject.id,
            resource_key=body.resource_key,
        )
    return {"accepted": True}


def review_digest(prep):
    return digest(
        {
            k: v
            for k, v in prep.items()
            if k not in {"manager_review", "source_review", "destination_review"}
        }
    )


async def role_department_review(service, subject, request_id, side, body):
    """Record a department lead's independent, plan-bound role-change confirmation."""
    async with service.connection() as conn, conn.transaction():
        row = await load(conn, subject, request_id, for_update=True)
        if row["mode"] != "role_change":
            raise ApprovalError(409, "personnel_role_review_not_applicable")
        expected(row, body.expected_version)
        prep = row["preparation"] or {}
        bound = prep.get("role_change_templates")
        if not bound:
            raise ApprovalError(409, "personnel_inventory_required")
        old, new = bound["templates"]
        department = old["department_id"] if side == "source" else new["department_id"]
        member = await ensure_active_member(conn, subject)
        departments = await managed_departments_for(conn, subject)
        if (
            not member
            or not member["is_lead"]
            or department not in departments
            or subject.id in {row["requester"], row["person_id"]}
        ):
            raise ApprovalError(403, "personnel_role_department_lead_required")
        decision = await service.policy.authorize(
            PolicyQuery(
                subject=subject,
                action="personnel.role_change_review",
                resource=PolicyResource(
                    type="personnel", id=row["person_id"], department_id=department
                ),
                context=PolicyContext(
                    target_id=row["person_id"],
                    target_department=department,
                    requester_id=subject.id,
                    managed_departments=departments,
                ),
            )
        )
        if decision.degraded:
            raise ApprovalError(503, "personnel_policy_unavailable")
        if not decision.allow:
            raise ApprovalError(403, "personnel_policy_denied")
        evidence = {
            "actor": subject.id,
            "subject_digest": digest(subject.model_dump(mode="json")),
            "department_id": department,
            "template_digest": digest(bound),
            "preparation_digest": review_digest(prep),
        }
        key = side + "_review"
        if prep.get(key) and prep[key] != evidence:
            raise ApprovalError(409, "personnel_role_review_conflict")
        prep = {**prep, key: evidence}
        await conn.execute(
            "UPDATE personnel_requests SET preparation=%s,status=%s,"
            "reason=NULL,due_at=now(),updated_at=now() WHERE id=%s",
            (
                Jsonb(prep),
                "queued" if prep.get("manager_review") else "waiting_handover_review",
                request_id,
            ),
        )
        await event(
            conn,
            row,
            key + ":" + digest(evidence),
            "role_department_confirmed",
            subject.id,
            department_id=department,
        )
    return await get(service, subject, request_id)


async def review(service, subject, request_id, body):
    async with service.connection() as conn, conn.transaction():
        await lock(conn, subject.tenant)
        row = await load(conn, subject, request_id, for_update=True)
        expected(row, body.expected_version)
        member = await target(conn, subject, row["person_id"])
        await permit(conn, service, subject, member, "personnel.handover_review")
        own = await ensure_active_member(conn, subject)
        if not own or not own["is_lead"] or subject.id in {row["person_id"], row["requester"]}:
            raise ApprovalError(403, "personnel_independent_manager_required")
        prep = row["preparation"]
        if not prep:
            raise ApprovalError(409, "personnel_inventory_required")
        await check_acceptances(conn, row, prep)
        evidence = {
            "actor": subject.id,
            "subject_digest": digest(subject.model_dump(mode="json")),
            "preparation_digest": review_digest(prep),
            "reason": body.reason,
            "failure_policy": body.failure_policy,
        }
        if prep.get("manager_review") and prep["manager_review"] != evidence:
            raise ApprovalError(409, "personnel_manager_review_conflict")
        prep = {**prep, "manager_review": evidence}
        await conn.execute(
            "UPDATE personnel_requests SET preparation=%s,status='queued',due_at=now(),"
            "reason=NULL,updated_at=now() WHERE id=%s",
            (Jsonb(prep), request_id),
        )
        await event(
            conn,
            row,
            "review:" + str(row["version"]),
            "handover_reviewed",
            subject.id,
            failure_policy=body.failure_policy,
        )
    return await get(service, subject, request_id)


async def check_review(conn, service, row, prep):
    if row["mode"] == "expiry":
        return
    evidence = prep.get("manager_review") or {}
    actor = service.current_subject(evidence.get("actor"), row["tenant"])
    if (
        not actor
        or actor.id in {row["requester"], row["person_id"]}
        or digest(actor.model_dump(mode="json")) != evidence.get("subject_digest")
        or review_digest(prep) != evidence.get("preparation_digest")
    ):
        raise ApprovalError(409, "personnel_manager_review_required_or_changed")
    member = await target(conn, actor, row["person_id"])
    await permit(conn, service, actor, member, "personnel.handover_review")
    own = await ensure_active_member(conn, actor)
    if not own or not own["is_lead"]:
        raise ApprovalError(403, "personnel_manager_revoked")
    if row["mode"] == "role_change":
        from core.access_lifecycle.role_change import templates

        bound = await templates(conn, row)
        if "authorization_valid_until" not in (prep.get("role_change_templates") or {}):
            bound.pop("authorization_valid_until", None)
        if "resources" not in (prep.get("role_change_templates") or {}):
            bound.pop("resources", None)
        old, new = bound["templates"]
        required = {}
        if (
            new["department_id"] != old["department_id"]
            or prep.get("additions")
            or row.get("parent_execution_id")
        ):
            required = {
                "source_review": old["department_id"],
                "destination_review": new["department_id"],
            }
        for key, department in required.items():
            saved = prep.get(key) or {}
            actor = service.current_subject(saved.get("actor"), row["tenant"])
            reviewer = (
                await (
                    await conn.execute(
                        "SELECT department_id,is_lead,active FROM org_members "
                        "WHERE tenant=%s AND id=%s",
                        (row["tenant"], saved.get("actor")),
                    )
                ).fetchone()
                if actor
                else None
            )
            if (
                not actor
                or not reviewer
                or not reviewer["active"]
                or not reviewer["is_lead"]
                or department not in await managed_departments_for(conn, actor)
                or actor.id in {row["requester"], row["person_id"]}
                or digest(actor.model_dump(mode="json")) != saved.get("subject_digest")
                or saved.get("department_id") != department
                or saved.get("template_digest") != digest(bound)
                or saved.get("preparation_digest") != review_digest(prep)
            ):
                raise ApprovalError(409, "personnel_role_department_review_required_or_changed")
            await permit(
                conn,
                service,
                actor,
                {"id": row["person_id"], "department_id": department},
                "personnel.role_change_review",
            )
        if new["department_id"] != old["department_id"] and len(
            {prep[k]["actor"] for k in required}
        ) != len(required):
            raise ApprovalError(409, "personnel_role_reviews_require_independent_actors")


async def readable(conn, service, subject, row):
    member = await target(conn, subject, row["person_id"])
    projected_role_change = (
        row["mode"] == "role_change"
        and row["status"] in {"completed", "partial_complete", "superseded"}
        and member["department_id"] == row["facts"].get("target_department_id")
    )
    if member["department_id"] != row["department_id"] and not projected_role_change:
        raise ApprovalError(403, "personnel_directory_changed")
    if subject.id in {row["requester"], row["person_id"]}:
        return True
    if projected_role_change:
        own = await ensure_active_member(conn, subject)
        if (
            own
            and own["department_id"] == row["department_id"]
            and subject.id
            in {
                (row["hr_confirmation"] or {}).get("actor"),
                ((row["preparation"] or {}).get("source_review") or {}).get("actor"),
                ((row["preparation"] or {}).get("manager_review") or {}).get("actor"),
            }
        ):
            await permit(
                conn,
                service,
                subject,
                {"id": row["person_id"], "department_id": row["department_id"]},
                "personnel.read",
            )
            return True
    if row["mode"] == "role_change":
        own = await ensure_active_member(conn, subject)
        departments = await managed_departments_for(conn, subject)
        if (
            own
            and row["facts"].get("target_department_id") in departments
            and subject.has_role("team_lead", "security_admin", "hr")
        ):
            await permit(
                conn,
                service,
                subject,
                {"id": row["person_id"], "department_id": row["facts"]["target_department_id"]},
                "personnel.read",
            )
            return True
    try:
        await permit(conn, service, subject, member, "personnel.read")
        return True
    except ApprovalError as exc:
        if exc.status != 403:
            raise
    # A receiver gets only its assigned handover; it never gets the subject's inventory.
    recipients = [
        r for r in (row["preparation"] or {}).get("recipients", []) if r["person_id"] == subject.id
    ]
    if not recipients:
        raise ApprovalError(403, "personnel_read_forbidden")
    for recipient in recipients:
        try:
            account = await qualified_account(
                conn,
                subject.tenant,
                recipient["system"],
                recipient["account_id"],
                row["department_id"],
                receiver=True,
            )
        except GrantError as exc:
            raise ApprovalError(403, "personnel_recipient_binding_changed") from exc
        if account["person_id"] != subject.id:
            raise ApprovalError(403, "personnel_recipient_binding_changed")
    return False


async def get(service, subject, request_id, *, after=0):
    async with service.connection() as conn:
        row = await load(conn, subject, request_id)
        recovery = await (
            await conn.execute(
                "SELECT r.personnel_id,r.source_request_id,r.execution_id,r.requested_by,"
                "r.status,COALESCE(j.last_error,r.reason) AS reason,r.updated_at,"
                "a.status AS execution_status,a.current_gate FROM "
                "personnel_recoveries r "
                "LEFT JOIN approval_requests a ON a.id=r.execution_id "
                "LEFT JOIN background_jobs j ON j.request_id=r.execution_id "
                "WHERE r.personnel_id=%s",
                (request_id,),
            )
        ).fetchone()
        full_visibility = await readable(conn, service, subject, row)
        events = await (
            await conn.execute(
                "SELECT id,status,actor,summary,created_at FROM personnel_events "
                "WHERE request_id=%s AND id>%s ORDER BY id LIMIT 200",
                (request_id, after),
            )
        ).fetchall()
        prep = row["preparation"] or {}
        receiver_only = not full_visibility
        approval_view = None
        checklist = prep.get("checklist", [])
        effects = []
        execution = None
        if row["execution_id"]:
            if full_visibility:
                try:
                    approval_view = await service.get(row["execution_id"], subject)
                except ApprovalError as exc:
                    if exc.status not in {403, 404}:
                        raise
            execution = await (
                await conn.execute(
                    "SELECT id,status,current_gate,snapshot FROM approval_requests "
                    "WHERE id=%s AND tenant=%s",
                    (row["execution_id"], row["tenant"]),
                )
            ).fetchone()
            doc = execution.pop("snapshot")["lifecycle"]
            effects = await (
                await conn.execute(
                    "SELECT e.request_id,e.operation,e.system,e.resource_id,"
                    "e.receipt_key,e.created_at,"
                    "e.changes,r.status_code>=200 AND r.status_code<300 "
                    "AND r.response->'diff'=e.changes AS confirmed "
                    "FROM mockcorp_asset_effects e JOIN mockcorp_receipts r "
                    "ON r.tenant=e.tenant AND r.key=e.receipt_key "
                    "WHERE e.tenant=%s AND e.request_id=ANY(%s) "
                    "ORDER BY e.created_at,e.receipt_key",
                    (row["tenant"], [row["execution_id"], *doc.get("prior_requests", [])]),
                )
            ).fetchall()
            journal = await (
                await conn.execute(
                    "SELECT journal FROM execution_runs WHERE request_id=%s",
                    (execution["id"],),
                )
            ).fetchone()
            statuses = {
                s["step_id"]: s["status"]
                for s in (journal or {}).get("journal", {}).get("steps", [])
            }
            checklist = []
            for item in doc["dispositions"]:
                kind, _, rid = item["resource_id"].partition(":")
                confirmed = any(
                    e["confirmed"]
                    and e["system"] == item["system"]
                    and (
                        e["resource_id"] == item["resource_id"]
                        or (
                            kind == "mailbox"
                            and any(
                                c["collection"] == "mailboxes" and c["id"] == rid
                                for c in e["changes"]
                            )
                        )
                    )
                    for e in effects
                )
                state = (
                    "confirmed"
                    if confirmed
                    else item["destination"]
                    if item["destination"] in {"retain", "pending_disposal", "blocked"}
                    else statuses.get(item.get("step_id"), "not_executed")
                )
                checklist.append(
                    {
                        **{k: item[k] for k in ("system", "resource_id", "destination", "reason")},
                        "execution_status": state,
                        "actual": item.get("actual", {}),
                        "responsible_person": row["hr_confirmation"]["actor"],
                        "refund_confirmed": False,
                    }
                )
            execution["effects"] = (
                []
                if receiver_only
                else [
                    {k: v for k, v in e.items() if k != "changes"}
                    for e in effects
                    if e["request_id"] == row["execution_id"]
                ]
            )
            execution["retained_effects"] = (
                []
                if receiver_only
                else [
                    {k: v for k, v in e.items() if k != "changes"}
                    for e in effects
                    if e["request_id"] != row["execution_id"]
                ]
            )
        if receiver_only:
            own_keys = {
                r["system"] + "/" + r["resource_id"]
                for r in prep.get("recipients", [])
                if r["person_id"] == subject.id
            }
            checklist = [i for i in checklist if i["system"] + "/" + i["resource_id"] in own_keys]
        from core.access_lifecycle.presentation import actions, followup_owners, inventory_summary
        from core.graph.corrections import personnel_projection

        available, accepted_keys = await actions(
            conn, service, subject, row, full_visibility=full_visibility, recovery=recovery
        )
        owners = await followup_owners(conn, service, row) if full_visibility else []
        checklist = [
            {
                **item,
                "responsible_person": owners[0] if owners else None,
            }
            if item.get("execution_status") not in {"confirmed", "retain"}
            else item
            for item in checklist
        ]
        from core.graph.business_changes import handover_projection

        checklist = await handover_projection(
            conn,
            service,
            subject,
            row,
            checklist,
            [
                r
                for r in prep.get("recipients", [])
                if not receiver_only or r["person_id"] == subject.id
            ],
            effects,
            receiver_only=receiver_only,
        )
        return {
            "id": row["id"],
            "mode": row["mode"],
            "version": row["version"],
            "requester": row["requester"],
            "target_person_id": row["person_id"],
            "department_id": row["department_id"],
            "target_department_id": row["facts"].get("target_department_id"),
            "target_job_role": row["facts"].get("target_job_role"),
            "status": row["status"],
            "reason": row["reason"],
            "actions": available,
            "corrections": await personnel_projection(conn, row["tenant"], row)
            if full_visibility
            else [],
            "inventory_summary": await inventory_summary(
                conn, row, full_visibility=full_visibility
            ),
            "effective_at": (row["hr_confirmation"] or {}).get("effective_at"),
            "checklist": checklist,
            "recipients": [
                {
                    **r,
                    "accepted": r["system"] + "/" + r["resource_id"] in accepted_keys,
                    "confirmation_version": row["version"],
                }
                for r in prep.get("recipients", [])
                if not receiver_only or r["person_id"] == subject.id
            ],
            "required_recipients": prep.get("required_recipients", []) if not receiver_only else [],
            "role_change_reviews": {
                key: prep[key]
                for key in ("source_review", "destination_review")
                if key in prep and not receiver_only
            },
            "execution": execution,
            "approval_view": approval_view,
            "recovery": recovery if not receiver_only else None,
            "next_responsible_person": owners[0] if owners else None,
            "followup": {
                "candidate_ids": owners,
                "status": "qualified_contacts" if owners else "pending_assignment",
                "action": "personnel_review_remaining_scope",
            }
            if full_visibility
            else None,
            "events": [] if receiver_only else events,
            "next_cursor": events[-1]["id"] if events else after,
            "time_zone": "Asia/Shanghai",
        }


async def validate_confirmation(conn, service, row):
    confirmation = row["hr_confirmation"]
    if not confirmation:
        raise ApprovalError(409, "personnel_hr_confirmation_required")
    confirmed_status(row["mode"], confirmation.get("employment_status"))
    authority = service.current_subject(confirmation["actor"], row["tenant"])
    if not authority or digest(authority.model_dump(mode="json")) != confirmation["subject_digest"]:
        raise ApprovalError(403, "personnel_hr_authority_changed")
    person = await target(conn, authority, row["person_id"])
    await permit(
        conn,
        service,
        authority,
        person,
        "personnel.expiry_authorize" if row["mode"] == "expiry" else "personnel.hr_confirm",
    )
    if row["mode"] == "expiry":
        from core.access_lifecycle.expiry import verify

        await verify(conn, service, row)
    if dict(person) != confirmation["person"]:
        raise ApprovalError(409, "personnel_directory_changed")
    return authority


async def read_delegation(conn, service, request_id, authority_id, tenant):
    """Independent supplier check for a signed, purpose-bound service read."""
    authority = service.current_subject(authority_id, tenant)
    if not authority:
        raise ApprovalError(403, "personnel_inventory_authority_revoked")
    row = await load(conn, authority, request_id)
    if row["status"] not in {"queued", "preparing", "pending_assignment", "waiting_receivers"}:
        raise ApprovalError(403, "personnel_inventory_delegation_inactive")
    await validate_confirmation(conn, service, row)
    await permit(
        conn,
        service,
        authority,
        await target(conn, authority, row["person_id"]),
        "personnel.prepare",
    )
    return authority, row


async def coordinator(service, row):
    from core.assets.scope import checked_scope

    candidates = service.approver_candidates()
    for candidate in candidates:
        subject = service.current_subject(candidate["id"], row["tenant"])
        if not subject or subject.id in {row["requester"], row["person_id"]}:
            continue
        try:
            async with service.connection() as conn:
                await read_delegation(conn, service, row["id"], subject.id, row["tenant"])
                scope = await checked_scope(conn, service.policy, subject, row["person_id"])
                if all(s.allowed for s in scope.systems.values()) and scope.financial_feedback:
                    return subject
        except (ApprovalError, GrantError):
            continue
    raise ApprovalError(409, "personnel_complete_inventory_authority_unassigned")


async def due(service, limit=50):
    async with service.connection() as conn:
        # Repair the business view even when a terminal worker committed and exited
        # before projection. This never invokes a supplier or reopens a gate.
        projections = await (
            await conn.execute(
                "SELECT a.* FROM personnel_requests p JOIN approval_requests a "
                "ON a.tenant=p.tenant AND a.id=p.execution_id "
                "LEFT JOIN background_jobs j ON j.request_id=a.id "
                "WHERE p.status!='superseded' AND (j.updated_at>p.updated_at OR NOT EXISTS ("
                "SELECT 1 FROM personnel_events e WHERE e.request_id=p.id "
                "AND e.summary->>'execution_status'=a.status "
                "AND e.summary->>'gate_id' IS NOT DISTINCT FROM a.current_gate "
                "AND e.summary->>'reason' IS NOT DISTINCT FROM j.last_error)) "
                "ORDER BY p.updated_at,p.id LIMIT %s",
                (limit,),
            )
        ).fetchall()
        for execution in projections:
            await project_execution(conn, execution)
        rows = await (
            await conn.execute(
                "SELECT id FROM personnel_requests WHERE status IN "
                "('queued','waiting_effective','preparing','pending_assignment') AND due_at<=now() "
                "ORDER BY due_at,id LIMIT %s",
                (limit,),
            )
        ).fetchall()
    return ["personnel:" + r["id"] for r in rows]


async def run(jobs, request_id):
    from core.access_lifecycle.service import prepare
    from core.assets.service import InventoryService
    from core.graph.stages import issue_confirmation
    from core.tools.mcp_gateway import McpReadClient

    service = jobs.approvals
    async with service.session("personnel:" + request_id) as (conn, _):
        row = await (
            await conn.execute("SELECT * FROM personnel_requests WHERE id=%s", (request_id,))
        ).fetchone()
        if (
            not row
            or row["execution_id"]
            or row["status"]
            not in {"queued", "waiting_effective", "preparing", "pending_assignment"}
        ):
            return
        try:
            prior = await (
                await conn.execute(
                    "SELECT id,status,plan_hash FROM approval_requests WHERE id=%s AND tenant=%s",
                    (stable_id("execution:" + request_id), row["tenant"]),
                )
            ).fetchone()
            if prior:
                from core.access_lifecycle.expiry import approve_execution

                await approve_execution(service, row, prior)
                async with conn.transaction():
                    await conn.execute(
                        "UPDATE personnel_requests SET execution_id=%s,status='waiting_manager',"
                        "reason=NULL,updated_at=now() WHERE id=%s",
                        (prior["id"], request_id),
                    )
                    await event(
                        conn,
                        row,
                        "execution",
                        "waiting_manager",
                        "svc:personnel",
                        execution_id=prior["id"],
                    )
                return
            await validate_confirmation(conn, service, row)
            effective = datetime.fromisoformat(row["hr_confirmation"]["effective_at"])
            if effective > datetime.now(UTC):
                async with conn.transaction():
                    await conn.execute(
                        "UPDATE personnel_requests SET status='waiting_effective',due_at=%s,"
                        "reason='effective_at_pending',updated_at=now() WHERE id=%s",
                        (effective, request_id),
                    )
                    await event(
                        conn,
                        row,
                        "effective:" + str(row["version"]),
                        "waiting_effective",
                        "svc:personnel",
                        effective_at=effective.isoformat(),
                    )
                return
            subject = await coordinator(service, row)
            settings = jobs.settings_provider()
            inventory = InventoryService(
                service,
                settings.provider_grant_secret.get_secret_value(),
                settings.mockcorp_url,
                client=McpReadClient(settings, jobs.service_bearer()),
                delegation=request_id,
            )
            prep = row["preparation"]
            if not prep:
                snapshot = await inventory.create(
                    subject,
                    InventoryRequest(person_id=row["person_id"]),
                    jobs.service_bearer(),
                )
                if not snapshot.complete:
                    await event(
                        conn,
                        row,
                        "inventory_incomplete:" + snapshot.id,
                        "inventory_incomplete",
                        "svc:personnel",
                        snapshot_id=snapshot.id,
                    )
                    raise ApprovalError(409, "personnel_inventory_incomplete")
                resources, retained, additions = await difference(conn, row, snapshot)
                if row["mode"] == "role_change":
                    from core.access_lifecycle.role_change import ensure_reviewers

                    await ensure_reviewers(conn, service, row)
                if row["mode"] == "role_change" and not resources and not additions:
                    from core.access_lifecycle.role_change import prepare_without_effects

                    prep = await prepare_without_effects(conn, row, snapshot, subject)
                    async with conn.transaction():
                        await conn.execute(
                            "UPDATE personnel_requests SET preparation=%s,"
                            "status='waiting_handover_review',reason=NULL,updated_at=now() "
                            "WHERE id=%s",
                            (Jsonb(prep), request_id),
                        )
                        await event(
                            conn,
                            row,
                            "inventory:" + str(row["version"]),
                            "waiting_handover_review",
                            "svc:personnel",
                            snapshot_id=snapshot.id,
                        )
                    return
                case = CaseWrite(
                    mode=row["mode"],
                    subject_id=row["person_id"],
                    scope=LifecycleScope(
                        department_id=row["department_id"], resources=resources, retain=retained
                    ),
                    effective_at=effective,
                )
                case_id = stable_id("case:" + request_id + ":" + str(row["version"]))
                if row.get("parent_execution_id"):
                    parent = await service.row(conn, row["parent_execution_id"], subject)
                    parent_doc = parent["snapshot"]["lifecycle"]
                    saved_case = await (
                        await conn.execute(
                            "SELECT facts FROM access_lifecycle_cases WHERE tenant=%s AND id=%s",
                            (row["tenant"], parent_doc["case_id"]),
                        )
                    ).fetchone()
                    case, case_id = (
                        CaseWrite.model_validate(saved_case["facts"]),
                        parent_doc["case_id"],
                    )
                await conn.execute(
                    "INSERT INTO access_lifecycle_cases(id,tenant,subject_id,authority,facts) "
                    "VALUES(%s,%s,%s,%s,%s) ON CONFLICT(id) DO NOTHING",
                    (
                        case_id,
                        row["tenant"],
                        row["person_id"],
                        row["hr_confirmation"]["actor"],
                        Jsonb(case.model_dump(mode="json")),
                    ),
                )
                async with conn.transaction():
                    body = LifecycleRequest(
                        **case.model_dump(exclude={"authorization_valid_until", "formally_exited"}),
                        case_id=case_id,
                        version=1,
                        snapshot_id=snapshot.id,
                        supersedes=row.get("parent_execution_id"),
                    )
                    draft = await prepare(
                        service, inventory, subject, body, preview=True, personnel_id=request_id
                    )
                    document = draft["lifecycle"]
                    required = [
                        d["system"] + "/" + d["resource_id"]
                        for d in document["dispositions"]
                        if d["reason"] == "qualified_recipient_required"
                    ]
                    checklist = [
                        {k: d[k] for k in ("system", "resource_id", "destination", "reason")}
                        | {
                            "actual": d.get("actual", {}),
                            "responsible_person": row["hr_confirmation"]["actor"],
                            "refund_confirmed": False,
                        }
                        for d in document["dispositions"]
                    ]
                    prep = {
                        "snapshot_id": snapshot.id,
                        "body": body.model_dump(mode="json"),
                        "coordinator": subject.id,
                        "required_recipients": required,
                        "recipients": [],
                        "checklist": checklist,
                        "additions": additions,
                    }
                    if row["mode"] == "role_change":
                        prep["role_change_templates"] = document.get("role_change_templates")
                        prep["role_grant_binding"] = document.get("role_grant_binding")
                    unresolved = [
                        issue
                        for issue in draft.get("issues", [])
                        if not issue.startswith("qualified_recipient_required:")
                        and not (
                            required and issue.startswith("owner_transfer_required_before_revoke:")
                        )
                    ]
                    prep["issues"] = unresolved
                    status = (
                        "manual_required"
                        if unresolved
                        else "waiting_receivers"
                        if required
                        else ("queued" if row["mode"] == "expiry" else "waiting_handover_review")
                    )
                    await conn.execute(
                        "UPDATE personnel_requests SET preparation=%s,status=%s,reason=%s,"
                        "due_at=now(),updated_at=now() WHERE id=%s",
                        (Jsonb(prep), status, unresolved[0] if unresolved else None, request_id),
                    )
                    await event(
                        conn,
                        row,
                        "inventory:" + str(row["version"]),
                        status,
                        "svc:personnel",
                        snapshot_id=snapshot.id,
                    )
                if unresolved or required or row["mode"] != "expiry":
                    return
            if prep["coordinator"] != subject.id:
                raise ApprovalError(409, "personnel_preparer_changed_replan_required")
            await check_acceptances(conn, row, prep)
            await check_review(conn, service, row, prep)
            if prep.get("no_external_effects"):
                from core.access_lifecycle.role_change import complete_without_effects

                async with conn.transaction():
                    await lock(conn, row["tenant"])
                    await validate_confirmation(conn, service, row)
                    await check_review(conn, service, row, prep)
                    current = await inventory.get(subject, prep["snapshot_id"])
                    await complete_without_effects(conn, row, current)
                    await conn.execute(
                        "UPDATE personnel_requests SET status='completed',reason=NULL,"
                        "updated_at=now() WHERE id=%s",
                        (request_id,),
                    )
                    await service.audit.append(
                        conn,
                        row["tenant"],
                        "svc:personnel",
                        "personnel.role_confirmed",
                        {
                            "personnel_id": request_id,
                            "version": row["version"],
                            "external_effects": 0,
                        },
                    )
                    await event(
                        conn,
                        row,
                        "completed:" + str(row["version"]),
                        "completed",
                        "svc:personnel",
                        confirmed_effects=0,
                        reason="common_access_retained",
                    )
                return
            body = LifecycleRequest.model_validate(
                {
                    **prep["body"],
                    "recipient_mapping": [
                        {k: r[k] for k in ("system", "resource_id", "account_id")}
                        for r in prep["recipients"]
                    ],
                }
            )
            prepared = await prepare(service, inventory, subject, body, personnel_id=request_id)
            prepared.snapshot["lifecycle"]["personnel"] = {
                "id": request_id,
                "version": row["version"],
                "requester": row["requester"],
                "hr_digest": digest(row["hr_confirmation"]),
            }
            body = body.model_copy(
                update={
                    "auto_execute": True,
                    "confirmed_plan_digest": digest(prepared.snapshot["plan"]),
                    "auto_confirmation": issue_confirmation(
                        service, body, subject, prepared.plan, prepared.snapshot
                    ),
                }
            )
            result = await service.create(
                body,
                subject,
                stable_id("execution:" + request_id),
                lambda: ready(prepared),
            )
            from core.access_lifecycle.expiry import approve_execution

            await approve_execution(service, row, result)
            async with conn.transaction():
                await conn.execute(
                    "UPDATE personnel_requests SET execution_id=%s,status='waiting_manager',"
                    "reason=NULL,updated_at=now() WHERE id=%s",
                    (result["id"], request_id),
                )
                await event(
                    conn,
                    row,
                    "execution",
                    "waiting_manager",
                    "svc:personnel",
                    execution_id=result["id"],
                )
        except (ApprovalError, GrantError) as exc:
            status = "pending_assignment" if "unassigned" in exc.detail else "manual_required"
            async with conn.transaction():
                await conn.execute(
                    "UPDATE personnel_requests SET status=%s,reason=%s,"
                    "due_at=now()+interval '60 seconds',"
                    "updated_at=now() WHERE id=%s",
                    (status, exc.detail, request_id),
                )
                await event(
                    conn,
                    row,
                    "blocked:" + str(row["version"]) + ":" + exc.detail,
                    status,
                    "svc:personnel",
                    reason=exc.detail,
                )


async def ready(prepared):
    return prepared


async def check_acceptances(conn, row, prep):
    for recipient in prep["recipients"]:
        account = await qualified_account(
            conn,
            row["tenant"],
            recipient["system"],
            recipient["account_id"],
            row["department_id"],
            receiver=True,
        )
        acceptance = await (
            await conn.execute(
                "SELECT evidence FROM personnel_acceptances "
                "WHERE request_id=%s AND resource_key=%s "
                "AND account_id=%s AND person_id=%s",
                (
                    row["id"],
                    recipient["system"] + "/" + recipient["resource_id"],
                    recipient["account_id"],
                    account["person_id"],
                ),
            )
        ).fetchone()
        if not acceptance or acceptance["evidence"] != dict(account):
            raise ApprovalError(409, "personnel_receiver_acceptance_changed")
    if len(prep["recipients"]) != len(prep["required_recipients"]):
        raise ApprovalError(409, "personnel_receiver_acceptance_required")


async def difference(conn, row, snapshot):
    """Current registered job templates determine removals, never submitted resource IDs."""
    from core.access_lifecycle.contracts import ResourceKey

    if row["mode"] == "offboarding":
        return [], [], []
    if row["mode"] == "expiry":
        return [ResourceKey.model_validate(r) for r in row["facts"]["resources"]], [], []
    from core.access_lifecycle.role_change import templates

    binding = await templates(conn, row)
    old, new = binding["templates"]
    changed, common = [], []
    target_members = []
    for system, inventory in snapshot.systems.items():
        for resource in inventory.items:
            key = ResourceKey(system=system, resource_id=resource.id)
            facts = resource.facts
            selected = False
            if system == "code" and resource.resource_type == "membership":
                if facts["repo_id"] == new["repo_id"]:
                    target_members.append(resource)
                    selected = facts["permission"] != new["permission"]
                elif facts["repo_id"] == old["repo_id"]:
                    selected = True
            elif system == "code" and resource.resource_type == "repository":
                accounts = {
                    r.facts["external_id"] for r in inventory.items if r.resource_type == "account"
                }
                selected = (
                    old["repo_id"] != new["repo_id"]
                    and facts["id"] == old["repo_id"]
                    and bool(accounts & set(facts["owner_account_ids"]))
                )
            elif system == "ticket" and resource.resource_type == "ticket":
                selected = (
                    old["project_id"] != new["project_id"]
                    and facts["project_id"] == old["project_id"]
                    and facts["unfinished"]
                )
            if selected:
                changed.append(key)
            else:
                common.append(key)
    additions = (
        []
        if target_members
        else [
            {
                "system": "code",
                "repo_id": new["repo_id"],
                "permission": new["permission"],
                "department_id": new["department_id"],
            }
        ]
    )
    if row["facts"].get("temporary_access"):
        if target_members:
            raise ApprovalError(409, "temporary_access_existing_independent_membership_preserved")
        # Temporary grants add one independently approved instance. All existing
        # memberships, ownership, tickets and identity remain in the retain set.
        common = [*changed, *common]
        changed = []
    if additions and not changed:
        # The source account is an observed, explicit scope anchor for an additions-only case.
        anchor = next(
            (k for k in common if k.system == "code" and k.resource_id.startswith("account:")), None
        )
        if not anchor:
            raise ApprovalError(409, "role_change_unique_code_account_required")
        common.remove(anchor)
        changed.append(anchor)
    return changed, common, additions


async def verify_runtime(service, conn, execution):
    binding = execution["snapshot"].get("lifecycle", {}).get("personnel")
    if not binding:
        return
    row = await (
        await conn.execute(
            "SELECT * FROM personnel_requests WHERE id=%s AND tenant=%s",
            (binding["id"], execution["tenant"]),
        )
    ).fetchone()
    if (
        not row
        or row["version"] != binding["version"]
        or digest(row["hr_confirmation"]) != binding["hr_digest"]
    ):
        raise ApprovalError(409, "personnel_authorization_changed")
    await validate_confirmation(conn, service, row)
    await check_acceptances(conn, row, row["preparation"])
    await check_review(conn, service, row, row["preparation"])
    role_binding = execution["snapshot"]["lifecycle"].get("role_change_templates")
    if role_binding:
        from core.access_lifecycle.role_change import verify

        await verify(conn, row, role_binding)


async def project_execution(conn, execution):
    """Project committed state while retaining effects on stopped applications."""
    async with conn.transaction():
        await _project_execution(conn, execution)


async def _project_execution(conn, execution):
    doc = execution["snapshot"].get("lifecycle", {})
    binding = doc.get("personnel")
    if not binding:
        return
    latest = await (
        await conn.execute(
            "SELECT status,current_gate FROM approval_requests WHERE id=%s", (execution["id"],)
        )
    ).fetchone()
    effects = await (
        await conn.execute(
            "SELECT count(*) AS n FROM mockcorp_asset_effects WHERE tenant=%s AND request_id=%s",
            (execution["tenant"], execution["id"]),
        )
    ).fetchone()
    job = await (
        await conn.execute(
            "SELECT last_error FROM background_jobs WHERE request_id=%s",
            (execution["id"],),
        )
    ).fetchone()
    reason = job["last_error"] if job else None
    status = latest["status"]
    if status == "succeeded":
        unresolved = any(d["destination"] == "pending_disposal" for d in doc["dispositions"])
        status = "partial_complete" if unresolved else "completed"
    elif status in {"rejected", "cancelled", "expired", "blocked"}:
        status = "partial_complete" if effects["n"] else "manual_required"
    elif latest["current_gate"] == "identity":
        status = "waiting_security"
    elif status == "running":
        status = "reclaiming"
    else:
        status = "waiting_manager" if latest["current_gate"] == "foundation" else "waiting_approval"
    await conn.execute(
        "UPDATE personnel_requests SET status=%s,reason=%s,updated_at=now() WHERE id=%s "
        "AND status NOT IN ('superseded','recovery_completed')",
        (status, reason, binding["id"]),
    )
    await event(
        conn,
        {"id": binding["id"]},
        "execution:"
        + latest["status"]
        + ":"
        + str(latest["current_gate"])
        + ":"
        + digest({"effects": effects["n"], "reason": reason}),
        status,
        "svc:personnel",
        execution_status=latest["status"],
        gate_id=latest["current_gate"],
        confirmed_effects=effects["n"],
        reason=reason,
    )


async def list_requests(service, subject):
    result = []
    async with service.connection() as conn:
        await ensure_active_member(conn, subject)
        rows = await (
            await conn.execute(
                "SELECT * FROM personnel_requests WHERE tenant=%s ORDER BY created_at DESC,id",
                (subject.tenant,),
            )
        ).fetchall()
        for row in rows:
            try:
                await readable(conn, service, subject, row)
            except ApprovalError as exc:
                if exc.status != 403:
                    raise
                continue
            result.append(
                {k: row[k] for k in ("id", "mode", "person_id", "status", "reason", "created_at")}
            )
            if len(result) == 200:
                break
    return {"items": result}
