"""P6 failure handling uses P4 receipt-bound plans and independent P2 approval."""

from core.access_lifecycle import personnel
from core.access_lifecycle.contracts import LifecycleRequest
from core.access_lifecycle.service import prepare
from core.assets.contracts import InventoryRequest
from core.errors import ApprovalError
from core.graph.stages import issue_confirmation
from core.tools.grant import GrantError
from core.tools.preview_auth import digest


async def request(service, inventory, subject, request_id, version, bearer, jobs):
    async with service.connection() as conn:
        row = await personnel.load(conn, subject, request_id)
        if (
            row["mode"] != "role_change"
            or row["version"] != version
            or not row["execution_id"]
            or row["status"] == "superseded"
        ):
            raise ApprovalError(409, "personnel_recovery_source_required")
        member = await personnel.target(conn, subject, row["person_id"])
        await personnel.permit(conn, service, subject, member, "personnel.prepare")
        if subject.id in {row["person_id"], row["requester"]}:
            raise ApprovalError(403, "personnel_recovery_independent_authority_required")
        source = await service.row(conn, row["execution_id"], subject)
        if source["status"] not in {"blocked", "cancelled", "expired", "rejected"}:
            raise ApprovalError(409, "lifecycle_source_still_running")
        await personnel.check_review(conn, service, row, row["preparation"])
        from core.access_lifecycle.role_change import verify as verify_templates

        await verify_templates(conn, row, row["preparation"]["role_change_templates"])
        if (
            row["preparation"]["manager_review"]["failure_policy"]
            != "manual_receipt_bound_restore_preserve_common"
        ):
            raise ApprovalError(403, "personnel_recovery_policy_not_approved")
        from core.graph.stages import queue

        # Wake only reconciliation of the stopped original. Its status, gates,
        # credential, expiry and plan remain terminal/unchanged.
        await queue(
            conn, source, service.current_subject(source["requester"], row["tenant"]) or subject
        )
    # The existing worker reconciles uncertain calls using their original keys,
    # including stopped executions; it cannot renew their write authority.
    await jobs.run(row["execution_id"])
    async with service.connection() as conn:
        prior = await (
            await conn.execute(
                "SELECT * FROM personnel_recoveries WHERE personnel_id=%s", (request_id,)
            )
        ).fetchone()
        if prior and prior["execution_id"]:
            return dict(prior)
        committed = await (
            await conn.execute(
                "SELECT 1 FROM mockcorp_asset_effects WHERE tenant=%s AND "
                "request_id=ANY(%s) AND operation='code.grant_member'",
                (
                    row["tenant"],
                    [
                        row["execution_id"],
                        *source["snapshot"]["lifecycle"].get("prior_requests", []),
                    ],
                ),
            )
        ).fetchone()
        await conn.execute(
            "INSERT INTO "
            "personnel_recoveries(personnel_id,source_request_id,requested_by,status) "
            "VALUES(%s,%s,%s,'preparing') ON CONFLICT(personnel_id) DO NOTHING",
            (request_id, row["execution_id"], subject.id),
        )
    try:
        if committed:
            raise ApprovalError(409, "role_change_new_grant_committed_reconcile_forward")
        snapshot = await inventory.create(
            subject, InventoryRequest(person_id=row["person_id"]), bearer
        )
        body = LifecycleRequest.model_validate(
            {
                **row["preparation"]["body"],
                "snapshot_id": snapshot.id,
                "undo_request_id": row["execution_id"],
                "recipient_mapping": [],
            }
        )
        prepared = await prepare(service, inventory, subject, body, personnel_id=request_id)
        prepared.snapshot["lifecycle"]["personnel_recovery"] = {
            "id": request_id,
            "version": row["version"],
            "source_request_id": row["execution_id"],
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
            personnel.stable_id("recovery:" + row["execution_id"]),
            lambda: personnel.ready(prepared),
        )
        async with service.connection() as conn:
            await conn.execute(
                "UPDATE personnel_recoveries SET "
                "status='awaiting_approval',execution_id=%s,reason=NULL,updated_at=now() "
                "WHERE personnel_id=%s",
                (result["id"], request_id),
            )
    except (ApprovalError, GrantError) as exc:
        async with service.connection() as conn:
            await conn.execute(
                "UPDATE personnel_recoveries SET "
                "status='blocked',reason=%s,updated_at=now() WHERE personnel_id=%s "
                "AND execution_id IS NULL",
                (exc.detail, request_id),
            )
            await personnel.event(
                conn,
                row,
                "recovery_blocked:" + exc.detail,
                "recovery_blocked",
                subject.id,
                reason=exc.detail,
                responsible_person=row["hr_confirmation"]["actor"],
            )
    async with service.connection() as conn:
        result = await (
            await conn.execute(
                "SELECT * FROM personnel_recoveries WHERE personnel_id=%s", (request_id,)
            )
        ).fetchone()
    return dict(result)


async def verify(conn, service, execution):
    binding = execution["snapshot"].get("lifecycle", {}).get("personnel_recovery")
    if not binding:
        return
    row = await (
        await conn.execute(
            "SELECT * FROM personnel_requests WHERE tenant=%s AND id=%s",
            (execution["tenant"], binding["id"]),
        )
    ).fetchone()
    recovery = await (
        await conn.execute(
            "SELECT * FROM personnel_recoveries WHERE personnel_id=%s", (binding["id"],)
        )
    ).fetchone()
    if (
        not row
        or row["version"] != binding["version"]
        or not recovery
        or recovery["execution_id"] != execution["id"]
        or row["execution_id"] != binding["source_request_id"]
    ):
        raise ApprovalError(409, "personnel_recovery_binding_changed")
    await personnel.validate_confirmation(conn, service, row)
    await personnel.check_review(conn, service, row, row["preparation"])
    from core.access_lifecycle.role_change import verify as verify_templates

    await verify_templates(conn, row, row["preparation"]["role_change_templates"])
