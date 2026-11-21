"""P2 extensions: immutable stage contracts and short-lived fence acquisition."""

from datetime import UTC, datetime

from core.access_lifecycle.contracts import CaseWrite
from core.errors import ApprovalError
from core.tools.preview_auth import step_bindings


def contracts(row, plan, department):
    # Expiry of one receipt-bound seat is access revocation, with no payment,
    # refund or subscription cancellation. Keep the existing P6 expiry authority.
    seat_expiry = (
        row["snapshot"]["lifecycle"].get("mode") == "expiry"
        and len(plan.steps) == 1
        and plan.steps[0].operation == "money.unbind_seat"
    )
    groups = {"foundation": [], "access": [], "finance": [], "identity": [], "new_access": []}
    for step in plan.ordered_steps():
        gate = (
            "access"
            if seat_expiry
            else "new_access"
            if step.operation == "code.grant_member"
            else "foundation"
            if step.operation in {"code.transfer_owner", "ticket.transfer_assignee"}
            else "finance"
            if step.operation.startswith("money.")
            else "identity"
            if step.operation.startswith("identity.")
            else "access"
        )
        groups[gate].append(step.id)
    # Undo ownership must follow restoration of memberships, not forward stage order.
    if row["snapshot"]["lifecycle"].get("undo_request_id"):
        groups = {"access": groups["access"], "finance": groups["finance"]}
    bindings, result = step_bindings(plan), []
    completed = set()
    for name, ids in groups.items():
        if not ids:
            continue
        if any(not set(s.depends_on) <= completed | set(ids) for s in plan.steps if s.id in ids):
            raise ApprovalError(409, "lifecycle_stage_dependency_invalid")
        result.append(
            {
                "tenant": row["tenant"],
                "request_id": row["id"],
                "plan_version": 2,
                "plan_hash": row["plan_hash"],
                "gate_id": name,
                "stage_id": name,
                "ordinal": len(result) + 1,
                "steps": {sid: bindings[sid] for sid in ids},
                "required_capabilities": [
                    {"foundation": "team_lead.approve", "finance": "finance.approve"}.get(
                        name, "security_admin.approve"
                    )
                ],
                "candidate_scope": {
                    "department_id": (
                        row["snapshot"]["lifecycle"]["role_change_templates"]["templates"][1][
                            "department_id"
                        ]
                        if name == "new_access"
                        else department
                    ),
                    "exclude_requester": True,
                    "exclude_prior_approvers": True,
                    **(
                        {
                            "target_person_ids": [
                                row["snapshot"]["lifecycle"]["subject_id"],
                                row["snapshot"]["lifecycle"]["personnel"]["requester"],
                            ]
                        }
                        if row["snapshot"]["lifecycle"].get("personnel")
                        else {}
                    ),
                },
                "pass_condition": "one_current_qualified_independent_approver",
                "expires_at": row["expires_at"].isoformat(),
                "resource_bindings": {sid: row["snapshot"]["asset_bindings"][sid] for sid in ids},
                "quote_bindings": {},
            }
        )
        completed.update(ids)
    return result


async def acquire(conn, row):
    doc = row["snapshot"]["lifecycle"]
    # Serialize fence installation with all project-controlled supplier writes.
    # This transaction contains only local SQL and commits before the worker calls MCP.
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,24))", (row["tenant"],))
    await conn.execute(
        "SELECT tenant FROM mockcorp_state WHERE tenant=%s FOR UPDATE", (row["tenant"],)
    )
    case_row = await (
        await conn.execute(
            "SELECT * FROM access_lifecycle_cases WHERE id=%s AND tenant=%s",
            (doc["case_id"], row["tenant"]),
        )
    ).fetchone()
    if not case_row or case_row["version"] != doc["version"]:
        raise ApprovalError(409, "lifecycle_case_version_changed")
    old = await (
        await conn.execute(
            "SELECT * FROM access_lifecycle_fences WHERE tenant=%s AND subject_id=%s FOR UPDATE",
            (row["tenant"], doc["subject_id"]),
        )
    ).fetchone()
    if old and old["active"] and old["request_id"] != row["id"]:
        if old["request_id"] not in {doc.get("supersedes"), doc.get("undo_request_id")}:
            raise ApprovalError(409, "lifecycle_execution_isolated")
        prior = await (
            await conn.execute(
                "SELECT status FROM approval_requests WHERE id=%s", (old["request_id"],)
            )
        ).fetchone()
        if prior["status"] not in {"blocked", "cancelled", "expired", "succeeded", "rejected"}:
            raise ApprovalError(409, "lifecycle_source_still_running")
    users = await (
        await conn.execute(
            "SELECT DISTINCT a.identity_user_id FROM mockcorp_accounts a "
            "JOIN asset_account_links l "
            "USING(tenant,system,external_id) WHERE a.tenant=%s AND l.person_id=%s "
            "AND l.status='confirmed' AND a.identity_user_id IS NOT NULL",
            (row["tenant"], doc["subject_id"]),
        )
    ).fetchall()
    await conn.execute(
        "INSERT INTO access_lifecycle_fences(tenant,subject_id,request_id,case_id,user_ids) "
        "VALUES(%s,%s,%s,%s,%s) ON CONFLICT(tenant,subject_id) DO UPDATE SET "
        "request_id=EXCLUDED.request_id,case_id=EXCLUDED.case_id,user_ids=EXCLUDED.user_ids,"
        "active=true,version=access_lifecycle_fences.version+1",
        (
            row["tenant"],
            doc["subject_id"],
            row["id"],
            doc["case_id"],
            [u["identity_user_id"] for u in users],
        ),
    )


async def verify(conn, row):
    doc = row["snapshot"].get("lifecycle")
    if not doc:
        return
    case_row = await (
        await conn.execute(
            "SELECT * FROM access_lifecycle_cases WHERE id=%s AND tenant=%s",
            (doc["case_id"], row["tenant"]),
        )
    ).fetchone()
    fence = await (
        await conn.execute(
            "SELECT * FROM access_lifecycle_fences WHERE tenant=%s AND subject_id=%s",
            (row["tenant"], doc["subject_id"]),
        )
    ).fetchone()
    if (
        not case_row
        or case_row["version"] != doc["version"]
        or not fence
        or not fence["active"]
        or fence["request_id"] != row["id"]
    ):
        raise ApprovalError(409, "lifecycle_version_or_isolation_changed")
    case = CaseWrite.model_validate(case_row["facts"])
    if case.effective_at > datetime.now(UTC):
        raise ApprovalError(409, "lifecycle_not_effective")


async def complete(conn, row, *, cipher=None):
    doc = row["snapshot"].get("lifecycle")
    if doc and doc.get("personnel_recovery"):
        pid = doc["personnel_recovery"]["id"]
        await conn.execute(
            "UPDATE personnel_recoveries SET status='succeeded',reason=NULL,"
            "updated_at=now() WHERE personnel_id=%s AND execution_id=%s",
            (pid, row["id"]),
        )
        await conn.execute(
            "UPDATE personnel_requests SET status='recovery_completed',"
            "reason='target_role_not_applied',updated_at=now() WHERE id=%s",
            (pid,),
        )
        from core.access_lifecycle.personnel import event

        await event(
            conn,
            {"id": pid},
            "recovery_completed:" + row["id"],
            "recovery_completed",
            "svc:personnel",
            execution_id=row["id"],
        )
    if doc and doc.get("personnel") and doc.get("role_change_templates"):
        from core.access_lifecycle.role_change import complete as complete_role

        intake = await (
            await conn.execute(
                "SELECT * FROM personnel_requests WHERE id=%s AND tenant=%s",
                (doc["personnel"]["id"], row["tenant"]),
            )
        ).fetchone()
        await complete_role(conn, intake, row)
        if not doc.get("undo_request_id"):
            from core.access_lifecycle.personnel import project_execution

            # The directory, HR facts and intake status become visible together.
            # A separate worker projection would leave a window where the person
            # has moved but their still-running intake fails its directory check.
            await project_execution(conn, row)
    # Offboarding stays isolated. Other modes release the execution fence on success;
    # expiry restoration is still denied by the durable source case, independently of it.
    if doc and doc["mode"] in {"role_change", "onboarding_rollback", "expiry"}:
        await conn.execute(
            "UPDATE access_lifecycle_fences SET active=false WHERE tenant=%s AND request_id=%s",
            (row["tenant"], row["id"]),
        )
    if doc and doc["mode"] == "onboarding_rollback":
        from core.graph.onboarding_rollback import complete_source

        await complete_source(conn, row, cipher)
