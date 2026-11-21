"""Trusted case intake, dry run and P2/P3 plan preparation; no second executor."""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

from psycopg.types.json import Jsonb

from core.access_lifecycle.contracts import FAILURE_POLICY, CaseWrite, Disposition
from core.access_lifecycle.planner import build
from core.assets.accounts import qualified_account
from core.assets.evidence import successful_effect
from core.assets.operations import AssetChoice
from core.assets.scope import checked_scope
from core.assets.workflow import prepare_asset
from core.errors import ApprovalError
from core.graph.contracts import Plan, PlanStep
from core.graph.stages import issue_confirmation
from core.tools.grant import GrantError
from core.tools.preview_auth import digest


async def register(service, subject, body):
    # Only the trusted personnel/security workflow may establish mode and scope.
    if not subject.has_role("hr", "security_admin") or "assets.manage" not in subject.capabilities:
        raise ApprovalError(403, "lifecycle_case_authority_required")
    async with service.connection() as conn:
        scope = await checked_scope(conn, service.policy, subject, body.subject_id)
        from core.assets.registry import require_manage

        await require_manage(conn, service.policy, subject, scope.department_id)
        if body.scope.department_id != scope.department_id:
            raise ApprovalError(403, "lifecycle_scope_forbidden")
        cid = str(uuid4())
        async with conn.transaction():
            await conn.execute(
                "INSERT INTO access_lifecycle_cases(id,tenant,subject_id,authority,facts) "
                "VALUES(%s,%s,%s,%s,%s)",
                (
                    cid,
                    subject.tenant,
                    body.subject_id,
                    subject.id,
                    Jsonb(body.model_dump(mode="json")),
                ),
            )
            await service.audit.append(
                conn,
                subject.tenant,
                "user:" + subject.id,
                "lifecycle.case_registered",
                {"case_id": cid, "mode": body.mode},
            )
    return {"case_id": cid, "version": 1, **body.model_dump(mode="json")}


async def load_case(conn, subject, body):
    row = await (
        await conn.execute(
            "SELECT * FROM access_lifecycle_cases WHERE id=%s AND tenant=%s",
            (body.case_id, subject.tenant),
        )
    ).fetchone()
    if not row or row["version"] != body.version:
        raise ApprovalError(409, "lifecycle_case_version_changed")
    case = CaseWrite.model_validate(row["facts"])
    for field in ("mode", "subject_id", "scope", "effective_at", "source_request", "receipts"):
        if getattr(body, field) != getattr(case, field):
            raise ApprovalError(403, "lifecycle_trusted_case_mismatch")
    return case


async def source_resources(conn, service, subject, case):
    """Bind onboarding creations to actual successful supplier receipts, never input IDs."""
    if case.mode != "onboarding_rollback":
        return set()
    source = await service.row(conn, case.source_request, subject)
    await service.readable(source, subject, conn=conn)
    if source.get("workflow_version") != 2 or source["status"] not in {
        "succeeded",
        "blocked",
        "cancelled",
        "expired",
        "rejected",
    }:
        # A source that can still allocate a new, not-yet-mapped identity cannot be fenced
        # solely by the currently known personnel account IDs. Stop it before rollback.
        raise ApprovalError(409, "lifecycle_source_must_be_stopped_before_rollback")
    plan = service.cipher.open(source["execution_payload"], subject.tenant, source["id"])
    run = await (
        await conn.execute(
            "SELECT journal FROM execution_runs WHERE request_id=%s", (source["id"],)
        )
    ).fetchone()
    entries = {e["key"]: e for e in (run or {}).get("journal", {}).get("steps", []) if e.get("key")}
    kinds = {
        "code.invite_member": ("code", "membership"),
        "money.bind_seat": ("money", "user_binding"),
        "identity.create_user": ("identity", "account"),
        "identity.create_mailbox": ("identity", "mailbox"),
        "ticket.create_ticket": ("ticket", "ticket"),
    }
    result = set()
    from apps.mockcorp.preview import SCHEMAS

    from core.graph.contracts import Ref
    from core.tools.execution import idempotency_key

    outputs = {e["step_id"]: e["result"] for e in entries.values() if e.get("result")}
    for reference in case.receipts:
        entry = entries.get(reference.key)
        receipt = await (
            await conn.execute(
                "SELECT * FROM mockcorp_receipts WHERE tenant=%s AND key=%s",
                (subject.tenant, reference.key),
            )
        ).fetchone()
        step = next((s for s in plan.steps if entry and s.id == entry["step_id"]), None)
        if not receipt or not step or step.operation not in kinds or receipt["status_code"] != 201:
            raise ApprovalError(409, "lifecycle_source_creation_unconfirmed")
        try:
            args = {
                k: outputs[v.step][v.field] if isinstance(v, Ref) else v
                for k, v in step.arguments.items()
            }
            args = SCHEMAS[step.operation].model_validate(args).model_dump(mode="json")
            if (
                idempotency_key(subject.tenant, source["id"], source["plan_hash"], step, args)
                != reference.key
                or digest({"operation": step.operation, "payload": args}) != receipt["fingerprint"]
            ):
                raise ValueError("receipt_binding_mismatch")
            rid = receipt["response"]["result"]["id"]
            if receipt["response"].get("dry_run") is not False or not any(
                d.get("id") == rid and d.get("before") is None and d.get("after")
                for d in receipt["response"].get("diff", [])
            ):
                raise ValueError("source_did_not_create_resource")
        except (KeyError, ValueError) as exc:
            raise ApprovalError(409, "lifecycle_source_creation_unconfirmed") from exc
        system, kind = kinds[step.operation]
        result.add(system + "/" + kind + ":" + rid)
    return result


async def qualify_plan(conn, subject, case, plan, state, scope):
    issues = []
    for step in plan.steps if plan else []:
        p, system = step.arguments, step.operation.split(".")[0]
        try:
            if step.operation == "ticket.transfer_assignee":
                ticket = state["tickets"].get(p["resource_id"].split(":", 1)[1])
                if not ticket or ticket["project_id"] not in state["projects"]:
                    raise GrantError(409, "lifecycle_orphan_ticket")
            source = await qualified_account(
                conn,
                subject.tenant,
                system,
                p["source_account_id"],
                case.scope.department_id,
                allow_departed=case.mode == "offboarding",
            )
            if source["person_id"] != case.subject_id:
                raise GrantError(403, "lifecycle_source_person_mismatch")
            if "receiver_account_id" in p:
                target = await qualified_account(
                    conn,
                    subject.tenant,
                    system,
                    p["receiver_account_id"],
                    case.scope.department_id,
                    receiver=True,
                )
                if target["person_id"] == case.subject_id:
                    raise GrantError(409, "lifecycle_recipient_is_target")
                isolated = await (
                    await conn.execute(
                        "SELECT 1 FROM access_lifecycle_fences WHERE tenant=%s "
                        "AND subject_id=%s AND active",
                        (subject.tenant, target["person_id"]),
                    )
                ).fetchone()
                if isolated:
                    raise GrantError(409, "asset_receiver_lifecycle_isolated")
                if step.operation == "code.transfer_owner" and not any(
                    m["repo_id"] == p["resource_id"].split(":", 1)[1]
                    and m["user_id"] == target["identity_user_id"]
                    for m in state["members"].values()
                ):
                    raise GrantError(409, "asset_receiver_membership_required")
        except GrantError as exc:
            issues.append(step.id + ":" + exc.detail)
    # Inconsistent providers must not be mistaken for available capacity.
    users = {a["identity_user_id"] for own in scope.systems.values() for a in own.accounts}
    for collection, fields in (("members", ("repo_id", "user_id")), ("seats", ("item", "user_id"))):
        seen = set()
        for value in state[collection].values():
            if value["user_id"] not in users:
                continue
            if collection == "seats" and not value["active"]:
                continue
            pair = tuple(value[k] for k in fields)
            if pair in seen:
                issues.append("duplicate_binding:" + collection)
            seen.add(pair)
    for order in state["orders"].values():
        if order["id"] not in scope.systems["money"].resource_ids:
            continue
        if (
            sum(s["active"] and s["order_id"] == order["id"] for s in state["seats"].values())
            > order["quantity"]
        ):
            issues.append("capacity_inconsistent:" + order["id"])
    return issues


async def undo_plan(conn, service, subject, case, body, snapshot, *, personnel_id=None):
    source = await service.row(conn, body.undo_request_id, subject)
    await service.readable(source, subject, conn=conn)
    doc = source["snapshot"].get("lifecycle")
    if not doc or doc["case_id"] != body.case_id or doc.get("undo_request_id"):
        raise ApprovalError(409, "lifecycle_undo_source_mismatch")
    if doc.get("personnel") and doc["personnel"]["id"] != personnel_id:
        raise ApprovalError(403, "personnel_recovery_entry_required")
    source_ids = [source["id"], *doc.get("prior_requests", [])]
    # Reconcile committed receipts even when the worker timed out before saving success.
    run = await (
        await conn.execute(
            "SELECT jsonb_build_object('steps',COALESCE(jsonb_agg(e.value),'[]'::jsonb)) "
            "AS journal FROM execution_runs r CROSS JOIN LATERAL "
            "jsonb_array_elements(r.journal->'steps') e WHERE r.request_id=ANY(%s)",
            (source_ids,),
        )
    ).fetchone()
    effects = await (
        await conn.execute(
            "SELECT receipt_key FROM mockcorp_asset_effects WHERE tenant=%s AND request_id=ANY(%s) "
            "ORDER BY created_at DESC,receipt_key",
            (subject.tenant, source_ids),
        )
    ).fetchall()
    keys = {e["receipt_key"] for e in effects}
    issues = [
        "unknown_result_requires_reconciliation:" + e["step_id"]
        for e in (run or {}).get("journal", {}).get("steps", [])
        if e.get("outcome_unknown") and e.get("key") not in keys
    ]
    dispositions, steps = [], []
    for item in effects:
        effect, original = await successful_effect(
            conn, service.cipher, subject.tenant, item["receipt_key"]
        )
        d = Disposition(
            system=effect["system"],
            resource_id=effect["resource_id"],
            discovery="discovered",
            destination="retain",
            reason="confirmed_effect",
        )
        dispositions.append(d)
        if case.mode in {"offboarding", "expiry", "onboarding_rollback"} or (
            case.authorization_valid_until and case.authorization_valid_until <= datetime.now(UTC)
        ):
            d.reason = "not_automatically_restorable:" + FAILURE_POLICY[case.mode]
            continue
        if effect["operation"] == "identity.soft_disable":
            d.reason = "identity_requires_new_personnel_authorization"
            continue
        from core.access_lifecycle.undo import preflight

        problem = await preflight(conn, subject.tenant, effect)
        if problem:
            d.destination, d.reason = "blocked", problem
            issues.append(problem + ":" + d.key())
            continue
        d.step_id = "restore_" + str(len(steps))
        d.destination, d.reason = "transfer", "difference_restore"
        steps.append(
            PlanStep(
                id=d.step_id,
                operation=effect["system"] + ".restore_asset",
                arguments=dict(
                    snapshot_id=snapshot.id,
                    person_id=case.subject_id,
                    resource_id=effect["resource_id"],
                    expected_version=effect["after_version"],
                    source_account_id=original["source_account_id"],
                    source_key=effect["receipt_key"],
                    source_request_id=effect["request_id"],
                ),
                risk="high",
                reversibility="compensable",
                rollback="manual_repair",
            )
        )
    # Restore membership before restoring responsibility. Supplier compares actual after revisions.
    memberships = [s.id for s in steps if s.arguments["resource_id"].startswith("membership:")]
    for step in steps:
        if step.arguments["resource_id"].startswith("repository:"):
            step.depends_on = memberships.copy()
    return dispositions, Plan(steps=steps) if steps else None, issues


async def prepare(service, inventory, subject, body, *, preview=False, personnel_id=None):
    snapshot = await inventory.get(subject, body.snapshot_id)
    prior_requests, completed = [], {}
    async with service.connection() as conn:
        case = await load_case(conn, subject, body)
        scope = await checked_scope(conn, service.policy, subject, case.subject_id)
        if scope.department_id != case.scope.department_id or snapshot.person_id != case.subject_id:
            raise ApprovalError(403, "lifecycle_scope_changed")
        if body.supersedes:
            prior = await service.row(conn, body.supersedes, subject)
            await service.readable(prior, subject, conn=conn)
            binding = prior["snapshot"].get("lifecycle", {}).get("personnel")
            if binding:
                child = await (
                    await conn.execute(
                        "SELECT parent_execution_id FROM personnel_requests WHERE tenant=%s "
                        "AND id=%s",
                        (subject.tenant, personnel_id),
                    )
                ).fetchone()
                if not child or child["parent_execution_id"] != prior["id"]:
                    raise ApprovalError(403, "personnel_replan_entry_required")
            if prior["snapshot"].get("lifecycle", {}).get("case_id") != body.case_id or prior[
                "status"
            ] not in {"blocked", "cancelled", "expired", "succeeded", "rejected"}:
                raise ApprovalError(409, "lifecycle_replan_requires_stopped_source")
            prior_requests = [
                *prior["snapshot"]["lifecycle"].get("prior_requests", []),
                prior["id"],
            ]
            if len(prior_requests) > 20:
                raise ApprovalError(409, "lifecycle_replan_budget_exhausted")
            prior_effects = await (
                await conn.execute(
                    "SELECT receipt_key FROM mockcorp_asset_effects WHERE tenant=%s "
                    "AND request_id=ANY(%s) ORDER BY created_at,receipt_key",
                    (subject.tenant, prior_requests),
                )
            ).fetchall()
            confirmed_keys = {item["receipt_key"] for item in prior_effects}
            journals = await (
                await conn.execute(
                    "SELECT journal FROM execution_runs WHERE request_id=ANY(%s)",
                    (prior_requests,),
                )
            ).fetchall()
            if any(
                entry.get("outcome_unknown") and entry.get("key") not in confirmed_keys
                for saved in journals
                for entry in saved["journal"].get("steps", [])
            ):
                raise ApprovalError(409, "lifecycle_unknown_result_requires_reconciliation")
            from core.access_lifecycle.undo import preflight

            for item in prior_effects:
                effect, _ = await successful_effect(
                    conn, service.cipher, subject.tenant, item["receipt_key"]
                )
                if await preflight(conn, subject.tenant, effect, check_capacity=False):
                    raise ApprovalError(409, "lifecycle_previous_effect_changed_manual_repair")
                completed[effect["system"] + "/" + effect["resource_id"]] = Disposition(
                    system=effect["system"],
                    resource_id=effect["resource_id"],
                    discovery="discovered",
                    destination="transfer"
                    if effect["operation"] in {"code.transfer_owner", "ticket.transfer_assignee"}
                    else "revoke",
                    reason="confirmed_previous_effect",
                    actual={
                        "source_request": effect["request_id"],
                        "receipt_key": effect["receipt_key"],
                    },
                )
        if body.undo_request_id:
            dispositions, plan, issues = await undo_plan(
                conn, service, subject, case, body, snapshot, personnel_id=personnel_id
            )
        else:
            sources = await source_resources(conn, service, subject, case)
            dispositions, plan, issues = build(
                case, body, snapshot, scope, source_keys=sources, completed=set(completed)
            )
            dispositions = [d for d in dispositions if d.key() not in completed] + list(
                completed.values()
            )
        role_binding = None
        if personnel_id and case.mode == "role_change" and not body.undo_request_id:
            from core.access_lifecycle.personnel import load, validate_confirmation
            from core.access_lifecycle.role_change import transform

            personnel_row = await load(conn, subject, personnel_id)
            await validate_confirmation(conn, service, personnel_row)
            if personnel_row["person_id"] != case.subject_id:
                raise ApprovalError(403, "personnel_target_mismatch")
            plan, role_binding = await transform(conn, personnel_row, dispositions, plan, snapshot)
            current_grant = (
                next(
                    (
                        s.arguments["expected_version"]
                        for s in plan.steps
                        if s.operation == "code.grant_member"
                    ),
                    None,
                )
                if plan
                else None
            )
            confirmed_grant = (personnel_row["preparation"] or {}).get("role_grant_binding")
            if confirmed_grant and current_grant != confirmed_grant:
                raise ApprovalError(409, "role_change_reviewed_grant_changed")
        state = await (
            await conn.execute(
                "SELECT state FROM mockcorp_state WHERE tenant=%s", (subject.tenant,)
            )
        ).fetchone()
        issues += await qualify_plan(conn, subject, case, plan, state["state"], scope)
        if not snapshot.complete:
            issues.append("incomplete_four_system_snapshot")
        if case.effective_at > datetime.now(UTC):
            issues.append("lifecycle_not_effective")
    document = {
        "schema_version": 1,
        "case_id": body.case_id,
        "version": body.version,
        "mode": case.mode,
        "subject_id": case.subject_id,
        "snapshot_id": snapshot.id,
        "scope": case.scope.model_dump(mode="json"),
        "effective_at": case.effective_at.isoformat(),
        "source_request": case.source_request,
        "recipient_mapping": [r.model_dump() for r in body.recipient_mapping],
        "receipts": [r.model_dump() for r in case.receipts],
        "undo_request_id": body.undo_request_id,
        "supersedes": body.supersedes,
        "prior_requests": prior_requests,
        "failure_policy": FAILURE_POLICY[case.mode],
        "dispositions": [d.model_dump(mode="json") for d in dispositions],
        "inventory_keys": sorted(
            s + "/" + r.id for s, inv in snapshot.systems.items() for r in inv.items
        ),
        "capability_boundary": (
            "MockCorp conditional per-step writes; external providers require reconciliation; "
            "no global transaction"
        ),
    }
    if role_binding:
        document["role_change_templates"] = role_binding
        document["role_grant_binding"] = current_grant
    if issues or not plan:
        report = {
            "status": "blocked" if issues else "no_changes",
            "dry_run": True,
            "issues": sorted(set(issues)),
            "lifecycle": document,
            "ready_for_approval": False,
        }
        if preview:
            return report
        raise ApprovalError(409, "lifecycle_dry_run_blocked_or_no_changes")
    actions = [
        AssetChoice(operation=s.operation, arguments=s.model_dump(mode="json")["arguments"])
        for s in plan.steps
    ]
    try:
        prepared = await prepare_asset(
            service,
            inventory,
            subject,
            SimpleNamespace(actions=actions),
            lifecycle={"plan": plan, "document": document},
        )
    except (GrantError, ApprovalError) as exc:
        if not preview:
            raise
        return {
            "status": "blocked",
            "dry_run": True,
            "issues": [exc.detail],
            "lifecycle": document,
            "ready_for_approval": False,
        }
    if not preview:
        return prepared
    return {
        **prepared.snapshot,
        "dry_run": True,
        "issues": [],
        "ready_for_approval": True,
        "confirmation_digest": digest(prepared.snapshot["plan"]),
        "auto_confirmation": issue_confirmation(
            service, body, subject, prepared.plan, prepared.snapshot
        ),
    }
