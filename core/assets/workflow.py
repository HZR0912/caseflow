"""Server construction of bounded asset plans; clients cannot specify gates."""

from core.assets.evidence import restoration_digest, restoration_source
from core.assets.operations import ASSET_SCHEMAS, FOUNDATION_ACTIONS
from core.errors import ApprovalError
from core.graph.contracts import Plan, PlanStep
from core.graph.stages import issue_confirmation
from core.tools.payload import PreparedApproval
from core.tools.preview_auth import digest


async def prepare_asset(service, inventory, subject, body, *, lifecycle=None):
    steps, bindings, snapshots = [], {}, {}
    people, departments = set(), set()
    for index, action in enumerate(body.actions):
        if action.operation not in ASSET_SCHEMAS:
            raise ApprovalError(422, "asset_operation_unknown")
        schema = ASSET_SCHEMAS[action.operation]
        try:
            p = schema.model_validate(action.arguments).model_dump(mode="json")
        except ValueError as exc:
            raise ApprovalError(422, "invalid_tool_arguments") from exc
        sid = p["snapshot_id"]
        snapshot = snapshots.get(sid) or await inventory.get(subject, sid)
        snapshots[sid] = snapshot
        if not snapshot.complete or snapshot.person_id != p["person_id"]:
            raise ApprovalError(409, "asset_inventory_incomplete_or_target_changed")
        system = action.operation.split(".")[0]
        resource = next(
            (r for r in snapshot.systems[system].items if r.id == p["resource_id"]), None
        )
        async with service.connection() as conn:
            current = await (
                await conn.execute(
                    "SELECT scope FROM asset_inventory_snapshots "
                    "WHERE id=%s AND tenant=%s AND actor=%s",
                    (sid, subject.tenant, subject.id),
                )
            ).fetchone()
        if not current:
            raise ApprovalError(409, "asset_inventory_incomplete_or_target_changed")
        scope = current["scope"]
        if action.operation == "code.grant_member":
            bound = (lifecycle or {}).get("document", {}).get("role_change_templates")
            if not bound:
                raise ApprovalError(403, "role_change_grant_requires_personnel_plan")
            from core.access_lifecycle.role_change import grant_descriptor

            async with service.connection() as conn:
                descriptor = await grant_descriptor(conn, subject.tenant, p, bound)
            version, observed, state_digest = (
                digest(descriptor),
                snapshot.updated_at.isoformat(),
                digest(descriptor),
            )
            if version != p["expected_version"]:
                raise ApprovalError(409, "role_change_grant_parent_changed")
        elif action.operation.endswith("restore_asset"):
            async with service.connection() as conn:
                source = await service.row(conn, p["source_request_id"], subject)
                await service.readable(source, subject, conn=conn)
                effect = await restoration_source(
                    conn,
                    service.cipher,
                    subject.tenant,
                    p,
                    department=scope["department_id"],
                    resource_ids=scope["systems"][system]["resource_ids"],
                )
            if effect["system"] != system:
                raise ApprovalError(409, "asset_restore_source_mismatch")
            # Removed members may no longer appear; source evidence is explicit.
            version, observed = effect["after_version"], snapshot.updated_at.isoformat()
            state_digest = restoration_digest(effect)
        else:
            if (
                not resource
                or resource.version != p["expected_version"]
                or resource.protected
                or resource.unknown_reasons
            ):
                raise ApprovalError(409, "asset_resource_changed_protected_or_unknown")
            version, observed = resource.version, resource.observed_at.isoformat()
            state_digest = digest(resource.facts)
        if "receiver_account_id" in p:
            async with service.connection() as conn:
                receiver = await (
                    await conn.execute(
                        "SELECT a.identity_user_id,a.data,a.version,"
                        "(SELECT jsonb_agg(jsonb_build_array(l.person_id,l.status,l.version) "
                        "ORDER BY l.person_id) FROM asset_account_links l WHERE l.tenant=a.tenant "
                        "AND l.system=a.system AND l.external_id=a.external_id "
                        "AND l.status!='retired') "
                        "AS claims FROM mockcorp_accounts a WHERE a.tenant=%s AND a.system=%s "
                        "AND a.external_id=%s AND a.department_id=%s",
                        (subject.tenant, system, p["receiver_account_id"], scope["department_id"]),
                    )
                ).fetchone()
            if not receiver:
                raise ApprovalError(403, "asset_receiver_outside_scope")
            receiver_digest = digest(dict(receiver))
            if p["receiver_version"] is not None and p["receiver_version"] != receiver_digest:
                raise ApprovalError(409, "asset_receiver_version_changed")
            p["receiver_version"] = receiver_digest
        if p["source_account_id"] not in {
            a["external_id"] for a in scope["systems"][system]["accounts"]
        }:
            raise ApprovalError(403, "asset_source_not_in_scope")
        people.add(p["person_id"])
        departments.add(scope["department_id"])
        step_id = "asset_" + str(index)
        steps.append(
            PlanStep(
                id=step_id,
                operation=action.operation,
                arguments=p,
                risk="high",
                reversibility="compensable",
                rollback="independently_approved_restore_only",
            )
        )
        bindings[step_id] = dict(
            system=system,
            resource_id=p["resource_id"],
            version=version,
            expected_version=p["expected_version"],
            snapshot_id=sid,
            observed_at=observed,
            state_digest=state_digest,
        )
    if len(people) != 1 or len(departments) != 1:
        raise ApprovalError(409, "asset_workflow_single_target_required")
    if len(snapshots) != 1:
        raise ApprovalError(409, "asset_workflow_single_snapshot_required")
    if len({(s.operation.split(".")[0], s.arguments["resource_id"]) for s in steps}) != len(steps):
        raise ApprovalError(409, "asset_repeated_resource_requires_new_plan")
    foundation = [s.id for s in steps if s.operation in FOUNDATION_ACTIONS]
    access = [s for s in steps if s.id not in foundation]
    if lifecycle is None and (not foundation or not access):
        raise ApprovalError(409, "asset_workflow_requires_two_stages")
    if (
        lifecycle is None
        and len(access) > 1
        and any(s.operation == "identity.restore_asset" for s in access)
    ):
        raise ApprovalError(409, "asset_identity_restore_requires_separate_plan")
    if (
        lifecycle is None
        and any(s.operation.startswith("money.") for s in access)
        and any(not s.operation.startswith("money.") for s in access)
    ):
        raise ApprovalError(409, "asset_mixed_financial_stage_unsupported")
    if lifecycle is None:
        for step in access:
            step.depends_on = list(foundation)
    else:
        # Preserve the planner's DAG, while reusing P3's account/resource/evidence binding.
        ids = {s.id: steps[i].id for i, s in enumerate(lifecycle["plan"].steps)}
        for current, original in zip(steps, lifecycle["plan"].steps, strict=True):
            current.depends_on = [ids[d] for d in original.depends_on]
        for disposition in lifecycle["document"]["dispositions"]:
            if disposition.get("step_id"):
                disposition["step_id"] = ids[disposition["step_id"]]
    plan = Plan(steps=steps)
    snapshot = dict(
        status="awaiting_approval",
        business_type="access_change",
        asset_mode="asset_operations_v1",
        asset_bindings=bindings,
        facts={"department_id": next(iter(departments)), "target_person_id": next(iter(people))},
        plan=plan.model_dump(mode="json"),
        evidence=[],
        preview={"ready_for_approval": True, "ok": False, "status": "pending_stage_review"},
    )
    if lifecycle is not None:
        snapshot["lifecycle"] = lifecycle["document"]
        snapshot["business_type"] = lifecycle["document"]["mode"]
    return PreparedApproval(snapshot=snapshot, plan=plan)


async def preview_asset(service, inventory, subject, body):
    prepared = await prepare_asset(service, inventory, subject, body)
    return {
        **prepared.snapshot,
        "confirmation_digest": digest(prepared.snapshot["plan"]),
        "auto_confirmation": issue_confirmation(
            service, body, subject, prepared.plan, prepared.snapshot
        ),
    }
