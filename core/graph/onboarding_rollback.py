"""Turn a stopped P5 run into an independently authorized P4 difference rollback.

This is preparation, never compensation with the forward grant. A caller must be a
current, in-scope lifecycle case authority. The existing P4 inventory, planner,
confirmation, gates, worker and supplier remain the only write path.
"""

from datetime import UTC, datetime

from core.access_lifecycle.contracts import CaseWrite, LifecycleRequest
from core.access_lifecycle.service import prepare, register, source_resources
from core.assets.contracts import InventoryRequest
from core.assets.registry import require_manage
from core.assets.scope import checked_scope
from core.errors import ApprovalError
from core.tools.preview_auth import digest

STOPPED = {"blocked", "cancelled", "expired", "rejected"}
CREATIONS = {
    "identity.create_user": ("identity", "account"),
    "identity.create_mailbox": ("identity", "mailbox"),
    "code.invite_member": ("code", "membership"),
    "ticket.create_ticket": ("ticket", "ticket"),
}


async def prepare_rollback(service, inventory, subject, source_id, bearer, *, person_id=None):
    """Return a P4 case/request/preview; the caller must separately confirm and approve.

    The case is stable for this source/person. New snapshots are deliberately
    recollected and reauthorized on retry. No old snapshot or forward grant is an
    authorization to execute the reverse operation.
    """
    if not subject.has_role("hr", "security_admin") or "assets.manage" not in subject.capabilities:
        raise ApprovalError(403, "lifecycle_case_authority_required")
    async with service.session("p5-rollback:" + subject.tenant + ":" + source_id) as (conn, _):
        source = await service.row(conn, source_id, subject)
        await service.readable(source, subject, conn=conn)
        context = source["snapshot"].get("onboarding_p5")
        if not context or source.get("workflow_version") != 2:
            raise ApprovalError(409, "onboarding_rollback_requires_p5_source")
        if source["status"] not in STOPPED:
            raise ApprovalError(409, "lifecycle_source_must_be_stopped_before_rollback")
        if digest(source["snapshot"]) != source["plan_hash"]:
            raise ApprovalError(409, "approval_plan_changed")
        people = [p["person_id"] for p in context["hr_records"]]
        if person_id is None:
            if len(people) != 1:
                raise ApprovalError(422, "onboarding_rollback_target_person_required")
            person_id = people[0]
        if person_id not in people:
            raise ApprovalError(403, "onboarding_rollback_target_mismatch")
        scope = await checked_scope(conn, service.policy, subject, person_id)
        await require_manage(conn, service.policy, subject, scope.department_id)
        if scope.department_id != context["department_id"]:
            raise ApprovalError(403, "lifecycle_scope_changed")
        saved = await (
            await conn.execute(
                "SELECT journal FROM execution_runs WHERE request_id=%s", (source_id,)
            )
        ).fetchone()
        journal = (saved or {}).get("journal") or {}
        if any(e.get("outcome_unknown") for e in journal.get("steps", [])):
            raise ApprovalError(409, "lifecycle_unknown_result_requires_reconciliation")
        plan = service.cipher.open(source["execution_payload"], subject.tenant, source_id)
        prefix = "p" + str(people.index(person_id) + 1) + "_"
        entries = {e["step_id"]: e for e in journal.get("steps", [])}
        receipts, resources, retained = [], [], []
        for step in plan.ordered_steps():
            entry = entries.get(step.id, {})
            if not step.id.startswith(prefix) or entry.get("status") != "succeeded":
                continue
            if step.operation not in CREATIONS or not entry.get("key"):
                raise ApprovalError(409, "onboarding_rollback_source_effect_unsupported")
            receipt = await (
                await conn.execute(
                    "SELECT status_code,response FROM mockcorp_receipts WHERE tenant=%s AND key=%s",
                    (subject.tenant, entry["key"]),
                )
            ).fetchone()
            if not receipt or receipt["status_code"] != 201:
                raise ApprovalError(409, "lifecycle_source_creation_unconfirmed")
            result = receipt["response"].get("result") or {}
            if not result.get("id") or result["id"] != (entry.get("result") or {}).get("id"):
                raise ApprovalError(409, "lifecycle_source_creation_unconfirmed")
            system, kind = CREATIONS[step.operation]
            resource = {"system": system, "resource_id": kind + ":" + result["id"]}
            receipts.append({"key": entry["key"], "request_id": source_id})
            if system == "ticket":
                # P4 has no ticket deletion primitive. Do not invent a receiver,
                # silently close it, or hide the already committed business effect.
                retained.append({**resource, "reason": "created_ticket_requires_manual_disposal"})
            else:
                resources.append(resource)
        if not resources:
            return {
                "source_request_id": source_id,
                "person_id": person_id,
                "status": "manual_required" if retained else "no_changes",
                "case": None,
                "request": None,
                "preview": None,
                "retained": retained,
                "unknown": [],
            }
        body = CaseWrite.model_validate(
            {
                "mode": "onboarding_rollback",
                "subject_id": person_id,
                "scope": {
                    "department_id": scope.department_id,
                    "resources": resources,
                    "retain": [{k: r[k] for k in ("system", "resource_id")} for r in retained],
                },
                "effective_at": datetime.now(UTC),
                "source_request": source_id,
                "receipts": receipts,
            }
        )
        # Reuse P4's full frozen-plan/key/fingerprint/creation-diff proof before
        # accepting any target ID from a receipt as a rollback scope.
        actual = await source_resources(conn, service, subject, body)
        if not {r["system"] + "/" + r["resource_id"] for r in resources} <= actual:
            raise ApprovalError(409, "lifecycle_source_creation_unconfirmed")
        prior = await (
            await conn.execute(
                "SELECT id,version,facts FROM access_lifecycle_cases WHERE tenant=%s "
                "AND subject_id=%s AND facts->>'mode'='onboarding_rollback' "
                "AND facts->>'source_request'=%s ORDER BY created_at,id",
                (subject.tenant, person_id, source_id),
            )
        ).fetchall()
        if len(prior) > 1:
            raise ApprovalError(409, "onboarding_rollback_case_ambiguous")
        if prior:
            case = prior[0]
            existing = CaseWrite.model_validate(case["facts"])
            if any(
                getattr(existing, key) != getattr(body, key)
                for key in ("mode", "subject_id", "scope", "source_request", "receipts")
            ):
                raise ApprovalError(409, "onboarding_rollback_source_evidence_changed")
            case = {"case_id": case["id"], "version": case["version"], **case["facts"]}
        else:
            case = await register(service, subject, body)
        # The source session lock remains held across case creation and collection;
        # a duplicate preparation cannot register another case for this source.
        snapshot = await inventory.create(subject, InventoryRequest(person_id=person_id), bearer)
        request = LifecycleRequest.model_validate(
            {
                key: case[key]
                for key in (
                    "schema_version",
                    "case_id",
                    "version",
                    "mode",
                    "subject_id",
                    "scope",
                    "effective_at",
                    "source_request",
                    "receipts",
                )
            }
            | {"snapshot_id": snapshot.id}
        )
        preview = await prepare(service, inventory, subject, request, preview=True)
        from core.graph.stages import event

        async with conn.transaction():
            await event(
                conn,
                source,
                "onboarding_rollback_prepared:" + person_id + ":" + case["case_id"],
                "rollback_awaiting_confirmation"
                if preview.get("ready_for_approval")
                else "rollback_blocked",
                actor=subject.id,
                person_id=person_id,
                case_id=case["case_id"],
                failure_policy="onboarding_rollback",
                retained=retained,
                issues=preview.get("issues", []),
            )
        return {
            "source_request_id": source_id,
            "person_id": person_id,
            "status": "awaiting_independent_confirmation"
            if preview.get("ready_for_approval")
            else "blocked",
            "case": case,
            "request": request.model_dump(mode="json"),
            "preview": preview,
            "retained": retained,
            "unknown": preview.get("issues", []),
        }


async def complete_source(conn, row, cipher):
    """Publish proved P4 results in the same transaction as reverse completion.

    The original stopped request remains an immutable record of its forward
    effects. This event records a separate, independently approved operation;
    disabling an account never means that its historical resource was deleted.
    """
    from core.assets.evidence import successful_effect
    from core.graph.stages import event
    from core.tools.grant import GrantError

    doc = row["snapshot"].get("lifecycle") or {}
    if doc.get("mode") != "onboarding_rollback" or not doc.get("source_request"):
        return
    source = await (
        await conn.execute(
            "SELECT * FROM approval_requests WHERE tenant=%s AND id=%s",
            (row["tenant"], doc["source_request"]),
        )
    ).fetchone()
    if not source or not source["snapshot"].get("onboarding_p5"):
        return  # Historical P4 onboarding rollback retains its existing behavior.
    people = {p["person_id"] for p in source["snapshot"]["onboarding_p5"]["hr_records"]}
    if (
        source.get("workflow_version") != 2
        or doc["subject_id"] not in people
        or source["id"] == row["id"]
        or digest(source["snapshot"]) != source["plan_hash"]
        or not cipher
    ):
        raise ApprovalError(409, "onboarding_rollback_completion_binding_invalid")
    saved = await (
        await conn.execute("SELECT journal FROM execution_runs WHERE request_id=%s", (row["id"],))
    ).fetchone()
    entries = {e["step_id"]: e for e in (saved or {}).get("journal", {}).get("steps", [])}
    selected = {r["system"] + "/" + r["resource_id"] for r in doc["scope"]["resources"]}
    confirmed = []
    try:
        for step in row["snapshot"]["plan"]["steps"]:
            entry = entries.get(step["id"], {})
            if entry.get("status") != "succeeded" or entry.get("outcome_unknown"):
                raise ValueError("step_not_confirmed")
            effect, arguments = await successful_effect(conn, cipher, row["tenant"], entry["key"])
            if (
                effect["request_id"] != row["id"]
                or effect["person_id"] != doc["subject_id"]
                or effect["operation"] != step["operation"]
                or effect["system"] + "/" + effect["resource_id"] not in selected
                or arguments["person_id"] != doc["subject_id"]
                or effect["response"].get("result", {}).get("id")
                != (entry.get("result") or {}).get("id")
            ):
                raise ValueError("effect_binding_invalid")
            confirmed.append(
                dict(
                    step_id=step["id"],
                    operation=effect["operation"],
                    status="succeeded",
                    receipt_key=entry["key"],
                    system=effect["system"],
                    resource_id=effect["resource_id"],
                    outcome="inactive"
                    if effect["operation"] == "identity.soft_disable"
                    else "revoked",
                )
            )
    except (GrantError, KeyError, TypeError, ValueError) as exc:
        raise ApprovalError(409, "onboarding_rollback_completion_evidence_invalid") from exc
    if not confirmed:
        raise ApprovalError(409, "onboarding_rollback_completion_evidence_invalid")
    await event(
        conn,
        source,
        "onboarding_rollback_completed:" + row["id"],
        "rollback_completed",
        rollback_request_id=row["id"],
        case_id=doc["case_id"],
        person_id=doc["subject_id"],
        confirmed_steps=confirmed,
        resources=doc["scope"]["resources"],
        retained=doc["scope"]["retain"],
        original_status=source["status"],
        failure_policy="source_receipts_only_preserve_preexisting_assets",
    )


async def read_summary(conn, row):
    """Small source-authorized view; callers must first authorize reading `row`.

    Successful result claims come only from the transactionally emitted proof
    event above. No lifecycle snapshot, other person's facts or provider state
    is returned to the source applicant.
    """
    context = row.get("snapshot", {}).get("onboarding_p5")
    if not context:
        return []
    people = [p["person_id"] for p in context["hr_records"]]
    cases = await (
        await conn.execute(
            "SELECT id,subject_id FROM access_lifecycle_cases WHERE tenant=%s "
            "AND subject_id=ANY(%s) AND facts->>'mode'='onboarding_rollback' "
            "AND facts->>'source_request'=%s ORDER BY created_at,id",
            (row["tenant"], people, row["id"]),
        )
    ).fetchall()
    events = await (
        await conn.execute(
            "SELECT status,created_at,summary FROM workflow_events WHERE tenant=%s "
            "AND request_id=%s AND status IN "
            "('rollback_awaiting_confirmation','rollback_blocked','rollback_completed') "
            "ORDER BY id",
            (row["tenant"], row["id"]),
        )
    ).fetchall()
    result = []
    for case in cases:
        own = [
            e
            for e in events
            if e["summary"].get("case_id") == case["id"]
            and e["summary"].get("person_id") == case["subject_id"]
        ]
        requests = await (
            await conn.execute(
                "SELECT id,status FROM approval_requests WHERE tenant=%s "
                "AND snapshot->'lifecycle'->>'case_id'=%s "
                "AND snapshot->'lifecycle'->>'source_request'=%s "
                "AND snapshot->'lifecycle'->>'subject_id'=%s ORDER BY created_at,id",
                (row["tenant"], case["id"], row["id"], case["subject_id"]),
            )
        ).fetchall()
        for reverse in requests or [{"id": None, "status": None}]:
            proof = next(
                (
                    e
                    for e in reversed(own)
                    if e["status"] == "rollback_completed"
                    and e["summary"].get("rollback_request_id") == reverse["id"]
                ),
                None,
            )
            latest = proof or (own[-1] if own else None)
            summary = (latest or {}).get("summary") or {}
            result.append(
                dict(
                    request_id=reverse["id"],
                    case_id=case["id"],
                    person_id=case["subject_id"],
                    status="succeeded"
                    if proof
                    else "pending_verification"
                    if reverse["status"] == "succeeded"
                    else reverse["status"] or (latest or {}).get("status", "prepared"),
                    confirmed_steps=summary.get("confirmed_steps", []) if proof else [],
                    resources=summary.get("resources", []),
                    retained=summary.get("retained", []),
                    observed_at=(latest or {}).get("created_at"),
                )
            )
    return result
