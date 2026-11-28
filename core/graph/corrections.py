"""Return for correction over the existing request/gate state machines."""

from uuid import NAMESPACE_URL, uuid5

from psycopg.types.json import Jsonb
from pydantic import Field

from core.errors import ApprovalError
from core.graph.contracts import StrictModel
from core.tools.preview_auth import digest


class ReturnForCorrection(StrictModel):
    operation_key: str = Field(min_length=8, max_length=100)
    source_version: str = Field(min_length=1, max_length=100)
    gate_id: str | None = Field(default=None, max_length=100)
    reason: str = Field(min_length=1, max_length=1000)
    fields: list[str] = Field(min_length=1, max_length=20)


async def project(conn, tenant, kind, source_id):
    rows = await (
        await conn.execute(
            "SELECT id,source_id,source_kind,business_type,reason,fields,actor,source_version,"
            "result_id,created_at,submitted_at FROM workspace_corrections "
            "WHERE tenant=%s AND source_kind=%s AND (source_id=%s OR result_id=%s) "
            "ORDER BY created_at,id",
            (tenant, kind, source_id, source_id),
        )
    ).fetchall()
    return rows


async def personnel_projection(conn, tenant, row):
    own = await project(conn, tenant, "personnel", row["id"])
    related = await (
        await conn.execute(
            "SELECT id,source_id,source_kind,business_type,reason,fields,actor,source_version,"
            "result_id,created_at,submitted_at FROM workspace_corrections "
            "WHERE tenant=%s AND source_kind='approval' AND business_type=%s "
            "AND (source_id=%s OR result_id=%s) ORDER BY created_at,id",
            (tenant, row["mode"], row["execution_id"], row["id"]),
        )
    ).fetchall()
    return sorted([*own, *related], key=lambda r: (r["created_at"], r["id"]))


async def personnel_for_execution(conn, tenant, execution_id):
    rows = await (
        await conn.execute(
            "SELECT * FROM personnel_requests WHERE tenant=%s AND execution_id=%s FOR UPDATE",
            (tenant, execution_id),
        )
    ).fetchall()
    if len(rows) != 1:
        raise ApprovalError(409, "correction_personnel_source_unproven")
    return rows[0]


async def return_request(service, subject, source_id, body, *, kind="approval"):
    from core.access_lifecycle import personnel
    from core.graph import stages

    if not body.reason.strip() or any(not f.strip() or len(f) > 100 for f in body.fields):
        raise ApprovalError(422, "correction_reason_and_fields_required")
    lock_id = source_id if kind == "approval" else "personnel:" + source_id
    async with service.session(lock_id) as (conn, _), conn.transaction():
        if kind == "approval":
            row = await service.row(conn, source_id, subject)
            await service.readable(row, subject, conn=conn)
        else:
            row = await personnel.load(conn, subject, source_id, for_update=True)
            await personnel.readable(conn, service, subject, row)
        prior = await (
            await conn.execute(
                "SELECT * FROM workspace_corrections WHERE tenant=%s AND actor=%s AND "
                "operation_key=%s",
                (subject.tenant, subject.id, body.operation_key),
            )
        ).fetchone()
        if prior:
            if (
                prior["source_kind"] != kind
                or prior["source_id"] != source_id
                or prior["input_hash"] != digest(body.model_dump())
            ):
                raise ApprovalError(409, "correction_operation_conflict")
            return {
                "correction": next(
                    item
                    for item in await project(conn, subject.tenant, kind, source_id)
                    if item["id"] == prior["id"]
                )
            }
        if await (
            await conn.execute(
                "SELECT 1 FROM workspace_corrections WHERE tenant=%s AND "
                "source_kind=%s AND source_id=%s",
                (subject.tenant, kind, source_id),
            )
        ).fetchone():
            raise ApprovalError(409, "correction_already_requested")
        if kind == "approval":
            row = await (
                await conn.execute(
                    "SELECT * FROM approval_requests WHERE id=%s FOR UPDATE", (source_id,)
                )
            ).fetchone()
            from core.procurement.manual_closure import require_open

            await require_open(conn, subject.tenant, source_id)
            stopped_request = row["status"] in {"blocked", "cancelled", "expired"} and bool(
                row["snapshot"].get("procurement") or row["snapshot"].get("onboarding_p5")
            )
            if row["workflow_version"] != 2 or (
                not stopped_request
                and row["status"]
                not in {
                    "awaiting_approval",
                    "pending_assignment",
                }
            ):
                raise ApprovalError(409, "correction_requires_waiting_gate")
            if row["plan_hash"] != body.source_version or row["current_gate"] != body.gate_id:
                raise ApprovalError(409, "correction_version_changed")
            gate = next(
                (g for g in await stages.gates(conn, source_id) if g["gate_id"] == body.gate_id),
                None,
            )
            if not gate or (gate["decision"] and not stopped_request):
                raise ApprovalError(409, "correction_requires_waiting_gate")
            await stages.require_gate(service, conn, row, gate, subject, replay=stopped_request)
            if stopped_request and row["snapshot"].get("onboarding_p5"):
                saved = await (
                    await conn.execute(
                        "SELECT journal FROM execution_runs WHERE request_id=%s", (source_id,)
                    )
                ).fetchone()
                if any(
                    entry.get("outcome_unknown")
                    or entry.get("status") in {"running", "partial_success"}
                    for entry in (saved or {}).get("journal", {}).get("steps", [])
                ):
                    raise ApprovalError(409, "onboarding_original_receipt_reconciliation_required")
            business_type = service.view(row)["business_type"]
            if business_type in {"offboarding", "role_change"}:
                parent = await personnel_for_execution(conn, subject.tenant, source_id)
                previous = await personnel_projection(conn, subject.tenant, parent)
                if parent["status"] == "superseded" or any(
                    c["source_id"] in {parent["id"], source_id} for c in previous
                ):
                    raise ApprovalError(409, "correction_already_requested")
                if await (
                    await conn.execute(
                        "SELECT 1 FROM personnel_recoveries WHERE personnel_id=%s "
                        "AND execution_id IS NOT NULL UNION ALL SELECT 1 FROM "
                        "personnel_requests WHERE parent_execution_id=%s LIMIT 1",
                        (parent["id"], source_id),
                    )
                ).fetchone():
                    raise ApprovalError(409, "personnel_successor_already_exists")
                # Stage return is not HR confirmation. The child starts at waiting_hr.
                row = {**row, "requester": parent["requester"]}
                await conn.execute(
                    "UPDATE personnel_requests SET status='superseded',"
                    "reason='returned_for_correction',updated_at=now() WHERE id=%s",
                    (parent["id"],),
                )
                await personnel.event(
                    conn,
                    parent,
                    "returned:" + body.operation_key,
                    "returned_for_correction",
                    subject.id,
                    reason=body.reason,
                    fields=body.fields,
                )
            if stopped_request:
                await stages.event(
                    conn,
                    row,
                    "returned:" + body.operation_key,
                    "returned_for_correction",
                    actor=subject.id,
                    reason=body.reason,
                    fields=body.fields,
                    gate_id=body.gate_id,
                )
                await stages.queue(
                    conn, row, service.current_subject(row["requester"], row["tenant"]) or subject
                )
            else:
                await stages.stop(conn, row, "cancelled", "returned_for_correction")
            await conn.execute(
                "UPDATE approval_gates SET revoked_at=COALESCE(revoked_at,now()) "
                "WHERE request_id=%s AND status!='completed'",
                (source_id,),
            )
        else:
            try:
                version = int(body.source_version)
            except ValueError as exc:
                raise ApprovalError(422, "correction_version_invalid") from exc
            if row["execution_id"]:
                if row["version"] != version or row["status"] == "superseded":
                    raise ApprovalError(409, "personnel_version_changed_or_execution_started")
                async with service.locked_session(conn, row["execution_id"]):
                    source = await service.row(conn, row["execution_id"], subject)
                    if source["status"] not in {"blocked", "cancelled", "rejected", "expired"}:
                        raise ApprovalError(409, "correction_requires_stopped_personnel_execution")
                    if await (
                        await conn.execute(
                            "SELECT 1 FROM personnel_recoveries WHERE personnel_id=%s "
                            "AND execution_id IS NOT NULL UNION ALL SELECT 1 FROM "
                            "personnel_requests WHERE parent_execution_id=%s LIMIT 1",
                            (source_id, source["id"]),
                        )
                    ).fetchone():
                        raise ApprovalError(409, "personnel_successor_already_exists")
            else:
                personnel.expected(row, version)
            member = await personnel.target(conn, subject, row["person_id"])
            await personnel.permit(conn, service, subject, member, "personnel.hr_confirm")
            if subject.id in {row["requester"], row["person_id"]}:
                raise ApprovalError(403, "correction_independent_reviewer_required")
            business_type = row["mode"]
            if row["execution_id"]:
                await conn.execute(
                    "UPDATE approval_gates SET revoked_at=COALESCE(revoked_at,now()) "
                    "WHERE request_id=%s AND status!='completed'",
                    (row["execution_id"],),
                )
                # The stopped original can reconcile old keys, never perform new writes.
                await stages.queue(
                    conn,
                    source,
                    service.current_subject(source["requester"], subject.tenant) or subject,
                )
            await conn.execute(
                "UPDATE personnel_requests SET "
                "status='superseded',reason='returned_for_correction',updated_at=now() WHERE id=%s",
                (source_id,),
            )
            await personnel.event(
                conn,
                row,
                "returned:" + body.operation_key,
                "returned_for_correction",
                subject.id,
                reason=body.reason,
                fields=body.fields,
            )
        cid = str(
            uuid5(NAMESPACE_URL, digest([subject.tenant, kind, source_id, body.operation_key]))
        )
        await conn.execute(
            "INSERT INTO "
            "workspace_corrections(id,tenant,source_kind,source_id,business_type,requester,actor,"
            "operation_key,input_hash,reason,fields,source_version) "
            "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                cid,
                subject.tenant,
                kind,
                source_id,
                business_type,
                row["requester"],
                subject.id,
                body.operation_key,
                digest(body.model_dump()),
                body.reason,
                Jsonb(body.fields),
                body.source_version,
            ),
        )
        await service.audit.append(
            conn,
            subject.tenant,
            "user:" + subject.id,
            "workspace.return_for_correction",
            {
                "correction_id": cid,
                "source_id": source_id,
                "source_kind": kind,
                "reason": body.reason,
                "fields": body.fields,
            },
            request_id=source_id if kind == "approval" else None,
        )
        return {
            "correction": next(
                item
                for item in await project(conn, subject.tenant, kind, source_id)
                if item["id"] == cid
            )
        }


async def bind_submission(
    conn,
    service,
    subject,
    correction_id,
    kind,
    business_type,
    result_id,
    input_hash,
    *,
    validated_procurement_source=None,
):
    row = await (
        await conn.execute(
            "SELECT * FROM workspace_corrections WHERE id=%s AND tenant=%s FOR UPDATE",
            (correction_id, subject.tenant),
        )
    ).fetchone()
    if not row:
        raise ApprovalError(403, "correction_requester_required")
    personnel_approval = (
        kind == "personnel"
        and row["source_kind"] == "approval"
        and row["business_type"] in {"offboarding", "role_change"}
    )
    if personnel_approval:
        parent = await personnel_for_execution(conn, subject.tenant, row["source_id"])
        if parent["requester"] != subject.id:
            raise ApprovalError(403, "correction_requester_required")
    elif row["requester"] != subject.id:
        raise ApprovalError(403, "correction_requester_required")
    if (
        (row["source_kind"] != kind and not personnel_approval)
        or row["business_type"] != business_type
        or row["source_id"] == result_id
    ):
        raise ApprovalError(409, "correction_business_mismatch")
    if row["result_id"]:
        if row["result_id"] != result_id or row["submitted_hash"] != input_hash:
            raise ApprovalError(409, "correction_already_submitted")
        return row
    if kind == "approval":
        parent = await service.row(conn, row["source_id"], subject)
        await service.readable(parent, subject, conn=conn)
        if validated_procurement_source is not None:
            if (
                business_type != "procurement"
                or row["source_id"] != validated_procurement_source
                or parent["plan_hash"] != row["source_version"]
                or parent["status"] not in {"cancelled", "blocked", "rejected", "expired"}
            ):
                raise ApprovalError(409, "correction_procurement_source_mismatch")
            return row
        journal = await (
            await conn.execute(
                "SELECT journal FROM execution_runs WHERE request_id=%s", (parent["id"],)
            )
        ).fetchone()
        # No replay under a new key when a previous step may already have effects.
        if any(
            s.get("status") not in {"pending", "not_started", "skipped"}
            for s in (journal or {}).get("journal", {}).get("steps", [])
        ):
            if business_type == "onboarding" and parent["snapshot"].get("onboarding_p5"):
                from core.graph.onboarding_continuation import source

                await source(conn, service.cipher, subject, correction_id)
                return row
            raise ApprovalError(409, "correction_existing_effects_require_scoped_reconciliation")
    return row


async def personnel_source(conn, service, subject, correction_id, body):
    """Bind a personnel correction to the same person and existing residual scope."""
    from core.access_lifecycle import personnel

    correction = await (
        await conn.execute(
            "SELECT * FROM workspace_corrections WHERE tenant=%s AND id=%s FOR UPDATE",
            (subject.tenant, correction_id),
        )
    ).fetchone()
    if not correction:
        raise ApprovalError(403, "correction_requester_required")
    if correction["source_kind"] == "approval":
        parent = await personnel_for_execution(conn, subject.tenant, correction["source_id"])
        source = await service.row(conn, correction["source_id"], subject)
        if source["plan_hash"] != correction["source_version"]:
            raise ApprovalError(409, "correction_version_changed")
    else:
        parent = await personnel.load(conn, subject, correction["source_id"], for_update=True)
    if parent["requester"] != subject.id:
        raise ApprovalError(403, "correction_requester_required")
    await personnel.readable(conn, service, subject, parent)
    if parent["person_id"] != body.target_person_id or parent["mode"] != body.business_type:
        raise ApprovalError(409, "correction_personnel_target_mismatch")
    if parent["execution_id"]:
        if any(
            getattr(body, field) != parent["facts"].get(field)
            for field in ("target_department_id", "target_job_role")
        ):
            raise ApprovalError(409, "correction_personnel_remaining_scope_changed")
        source = await service.row(conn, parent["execution_id"], subject)
        if source["status"] not in {"blocked", "cancelled", "expired", "rejected"}:
            raise ApprovalError(409, "correction_requires_stopped_personnel_execution")
    if correction["business_type"] != parent["mode"]:
        raise ApprovalError(409, "correction_business_mismatch")
    if not correction["result_id"]:
        successor = await (
            await conn.execute(
                "SELECT 1 FROM personnel_requests WHERE parent_execution_id=%s LIMIT 1",
                (parent["execution_id"],),
            )
        ).fetchone()
        if successor:
            raise ApprovalError(409, "personnel_successor_already_exists")
    return parent["execution_id"]


async def complete_submission(conn, service, subject, correction_id, result_id, input_hash):
    await conn.execute(
        "UPDATE workspace_corrections SET result_id=%s,submitted_hash=%s,submitted_at=now() "
        "WHERE id=%s AND result_id IS NULL",
        (result_id, input_hash, correction_id),
    )
    await service.audit.append(
        conn,
        subject.tenant,
        "user:" + subject.id,
        "workspace.correction_submitted",
        {"correction_id": correction_id, "result_id": result_id, "input_hash": input_hash},
    )
