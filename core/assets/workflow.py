"""Server construction of bounded asset plans; clients cannot specify gates."""

from core.assets.evidence import restoration_digest, restoration_source
from core.assets.operations import (
    ASSET_SCHEMAS,
    FOUNDATION_ACTIONS,
    SEAT_REBIND,
    SEAT_UNBIND,
    SingleSeatCondition,
    SingleSeatRebind,
)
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
        if p.get("case_digest") is not None:
            raise ApprovalError(403, "asset_aftercare_requires_verified_case")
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


async def _one(conn, query, params):
    return await (await conn.execute(query, params)).fetchone()


async def _case_source(service, conn, tenant, selection):
    """Recheck the exact original payment and historical (possibly settled) delivery."""
    from core.procurement.delivery import source_seat_evidence
    from core.procurement.manual_closure import require_open
    from core.procurement.seat_capacity import refund_state

    source = await _one(
        conn,
        "SELECT * FROM approval_requests WHERE tenant=%s AND id=%s",
        (tenant, selection["request_id"]),
    )
    if (
        not source
        or source["workflow_version"] != 2
        or source["snapshot"].get("onboarding_p5")
        or source["plan_hash"] != selection["source_plan_hash"]
        or (source["snapshot"].get("procurement") or {}).get("department_id")
        != selection["department_id"]
    ):
        raise ApprovalError(409, "seat_aftercare_source_unproven")
    requester = service.current_subject(selection["requester"], tenant)
    if requester is None or not requester.active:
        raise ApprovalError(403, "seat_aftercare_requester_inactive")
    await service.readable(source, requester, conn=conn)
    await require_open(conn, tenant, source["id"])
    try:
        proof = await source_seat_evidence(conn, service, source, subject=requester)
    except (ValueError, KeyError, TypeError) as exc:
        raise ApprovalError(409, "seat_aftercare_source_unproven") from exc
    if proof["reason"]:
        raise ApprovalError(409, proof["reason"])
    key, oid, item = (selection[k] for k in ("payment_receipt_key", "order_id", "item_id"))
    paid = next(
        (
            o
            for o in proof["orders"]
            if (o["receipt_key"], o["order_id"], o["item_id"]) == (key, oid, item)
        ),
        None,
    )
    live = await _one(
        conn,
        "SELECT state->'orders'->%s AS value FROM mockcorp_state WHERE tenant=%s",
        (oid, tenant),
    )
    order = (live or {}).get("value") or {}
    if (
        not paid
        or order.get("id") != oid
        or order.get("item") != item
        or refund_state(order).blocked
        or selection["seat_id"] in refund_state(order).refunded_ids
        or order.get("total_cents") != paid["paid_cents"]
        or order.get("quantity") != paid["quantity"]
        or order.get("currency") != "CNY"
    ):
        raise ApprovalError(409, "seat_aftercare_payment_unproven")
    delivered = next(
        (
            d
            for d in proof["deliveries"]
            if (
                d["seat_id"],
                d["order_id"],
                d["item_id"],
                d["receipt_key"],
                d["source_id"],
            )
            == (
                selection["seat_id"],
                oid,
                item,
                selection["delivery_receipt_key"],
                selection.get("delivery_request_id", source["id"]),
            )
        ),
        None,
    )
    if delivered is None:
        raise ApprovalError(409, "seat_aftercare_delivery_unproven")
    return source, delivered


async def _seat_receiver(conn, tenant, department, source, selection):
    from core.assets.accounts import qualified_account

    receivers = await (
        await conn.execute(
            "SELECT a.external_id,a.identity_user_id,a.data,a.version,"
            "(SELECT jsonb_agg(jsonb_build_array(x.person_id,x.status,x.version) "
            "ORDER BY x.person_id) FROM asset_account_links x WHERE x.tenant=a.tenant "
            "AND x.system=a.system AND x.external_id=a.external_id "
            "AND x.status!='retired') AS claims "
            "FROM asset_account_links l JOIN mockcorp_accounts a USING(tenant,system,external_id) "
            "WHERE a.tenant=%s AND a.system='money' AND l.person_id=%s AND l.status!='retired' "
            "AND a.department_id=%s AND NOT EXISTS (SELECT 1 FROM access_lifecycle_fences f "
            "WHERE f.tenant=l.tenant AND f.subject_id=l.person_id AND f.active) LIMIT 2",
            (tenant, selection["receiver_person_id"], department),
        )
    ).fetchall()
    if len(receivers) != 1:
        raise ApprovalError(403, "asset_receiver_outside_scope")
    receiver = dict(receivers[0])
    receiver_id = receiver.pop("external_id")
    await qualified_account(conn, tenant, "money", receiver_id, department, receiver=True)
    if receiver["identity_user_id"] == source["identity_user_id"]:
        raise ApprovalError(409, "asset_receiver_is_source")
    return dict(receiver_account_id=receiver_id, receiver_version=digest(receiver))


async def _seat_resource(service, conn, subject, case, snapshot_id):
    from core.assets.accounts import qualified_account
    from core.assets.scope import checked_scope
    from core.tools.grant import GrantError

    tenant, selection = subject.tenant, case["selection"]
    holder, department = selection["holder_person_id"], selection["department_id"]
    rid = "user_binding:" + selection["seat_id"]
    if service.current_subject(subject.id, tenant) != subject or not subject.active:
        raise ApprovalError(403, "seat_aftercare_handler_changed")
    await service.require(subject, "approval.create")
    try:
        scope = await checked_scope(conn, service.policy, subject, holder)
        row = await _one(
            conn,
            "SELECT scope_digest,result FROM asset_inventory_snapshots "
            "WHERE tenant=%s AND id=%s AND actor=%s AND person_id=%s "
            "AND status IN ('complete','partial')",
            (tenant, snapshot_id, subject.id, holder),
        )
        money = scope.systems["money"]
        if (
            not row
            or row["scope_digest"] != digest(scope.model_dump(mode="json"))
            or scope.department_id != department
            or not money.allowed
            or not scope.financial_feedback
            or selection["order_id"] not in money.resource_ids
        ):
            raise ApprovalError(403, "seat_aftercare_inventory_scope_changed")
        items = row["result"]["systems"]["money"]
        resource = next((r for r in items["items"] if r["id"] == rid), None)
        if (
            not items["complete"]
            or not resource
            or resource["protected"]
            or resource["unknown_reasons"]
        ):
            raise ApprovalError(409, "asset_resource_changed_protected_or_unknown")
        facts = resource["facts"]
        sources = [a for a in money.accounts if a["identity_user_id"] == facts.get("user_id")]
        if (
            len(sources) != 1
            or facts.get("active") is not True
            or (facts.get("order_id"), facts.get("item"))
            != (selection["order_id"], selection["item_id"])
        ):
            raise ApprovalError(409, "asset_seat_source_changed")
        source_id = sources[0]["external_id"]
        source = await qualified_account(conn, tenant, "money", source_id, department)
        if source["person_id"] != holder:
            raise ApprovalError(403, "asset_source_not_in_scope")
        receiver_args = {}
        if case.get("kind") != "refund_stop":
            receiver_args = await _seat_receiver(conn, tenant, department, source, selection)
            reserved = await _one(
                conn,
                "SELECT 1 FROM procurement_seat_refund_claims WHERE tenant=%s AND order_id=%s "
                "AND seat_id=%s AND state IN ('reserved','refunded')",
                (tenant, selection["order_id"], selection["seat_id"]),
            )
            if reserved:
                raise ApprovalError(409, "seat_refund_claim_changed")
    except GrantError as exc:
        raise ApprovalError(exc.status, exc.detail) from exc

    from core.procurement.delivery import current_seat

    original, historical = await _case_source(service, conn, tenant, selection)
    proof = await current_seat(conn, original, historical)
    if (
        proof["status"] != "verified"
        or proof["person_id"] != holder
        or proof["resource_version"] != resource["version"]
        or selection["resource_version"] != resource["version"]
    ):
        raise ApprovalError(409, "asset_version_conflict")
    schema = SingleSeatCondition if case.get("kind") == "refund_stop" else SingleSeatRebind
    p = schema(
        snapshot_id=snapshot_id,
        person_id=holder,
        resource_id=rid,
        expected_version=resource["version"],
        source_account_id=source_id,
        case_digest=digest(case),
        **receiver_args,
    ).model_dump(mode="json")
    binding = dict(
        system="money",
        resource_id=rid,
        version=p["expected_version"],
        expected_version=p["expected_version"],
        snapshot_id=snapshot_id,
        observed_at=resource["observed_at"],
        state_digest=digest(facts),
    )
    return p, binding


async def prepare_seat_rebind(
    service, inventory, subject, *, case_id: str, snapshot_id: str, selection: dict
):
    """Build a single-seat plan from an existing authorized snapshot, without supplier calls."""
    case = {
        "case_id": case_id,
        "handler": subject.id,
        "selection": {key: value for key, value in selection.items() if key != "reason"},
        "selection_digest": digest(selection),
    }
    async with service.connection() as conn:
        p, binding = await _seat_resource(service, conn, subject, case, snapshot_id)
    return _prepared_single_seat(case, p, binding, SEAT_REBIND)


def _prepared_single_seat(case, p, binding, operation):
    stop = operation == SEAT_UNBIND
    plan = Plan(
        steps=[
            PlanStep(
                id="asset_0",
                operation=operation,
                arguments=p,
                risk="high",
                reversibility="irreversible" if stop else "compensable",
                rollback="none" if stop else "independently_approved_rebind_only",
            )
        ]
    )
    return PreparedApproval(
        snapshot={
            "status": "awaiting_approval",
            "business_type": "access_change",
            "asset_mode": "asset_operations_v1",
            "asset_bindings": {"asset_0": binding},
            "seat_aftercare": case,
            "facts": {
                "department_id": case["selection"]["department_id"],
                "target_person_id": p["person_id"],
            },
            "plan": plan.model_dump(mode="json"),
            "evidence": [],
            "preview": {"ready_for_approval": True, "ok": False, "status": "pending_stage_review"},
        },
        plan=plan,
    )


async def checked_seat_case(service, conn, subject, case, *, asset_request_id=None, lock=False):
    from core.procurement.seat_aftercare import open_selection

    selection = case["selection"]
    persisted = await _one(
        conn,
        "SELECT * FROM procurement_seat_rebind_cases WHERE tenant=%s AND id=%s"
        + (" FOR UPDATE" if lock else ""),
        (subject.tenant, case["case_id"]),
    )
    if (
        not persisted
        or persisted["requester"] != selection["requester"]
        or persisted["source_request_id"] != selection["request_id"]
        or persisted["order_id"] != selection["order_id"]
        or persisted["seat_id"] != selection["seat_id"]
        or persisted["status"] != ("submitted" if asset_request_id else "pending_asset_review")
        or persisted["asset_request_id"] != asset_request_id
        or case["handler"] != subject.id
    ):
        raise ApprovalError(409, "seat_aftercare_case_changed")
    sealed = open_selection(service, persisted)
    if (
        digest(sealed) != case["selection_digest"]
        or {key: value for key, value in sealed.items() if key != "reason"} != selection
    ):
        raise ApprovalError(409, "seat_aftercare_sealed_selection_changed")
    return persisted


async def verify_seat_rebind(service, conn, row, plan, *, committed=False):
    case = row["snapshot"]["seat_aftercare"]
    handler = service.current_subject(row["requester"], row["tenant"])
    if handler is None or not handler.active:
        raise ApprovalError(403, "seat_aftercare_handler_changed")
    await checked_seat_case(service, conn, handler, case, asset_request_id=row["id"])
    if not committed:
        step = plan.steps[0]
        p, binding = await _seat_resource(
            service, conn, handler, case, step.arguments["snapshot_id"]
        )
        if p != step.arguments or binding != row["snapshot"]["asset_bindings"][step.id]:
            raise ApprovalError(409, "seat_aftercare_contract_changed")


async def checked_seat_stop(
    conn, subject, case, *, asset_request_id=None, lock=False, committed=False
):
    selection = case["selection"]
    saved = await _one(
        conn,
        "SELECT c.*,q.asset_request_id,q.stop_receipt_key,q.seat_id,q.state "
        "FROM procurement_seat_refund_cases c JOIN procurement_seat_refund_claims q "
        "ON q.case_id=c.id AND q.tenant=c.tenant AND q.order_id=c.order_id "
        "WHERE c.tenant=%s AND c.id=%s AND q.id=%s" + (" FOR UPDATE OF c,q" if lock else ""),
        (subject.tenant, case["case_id"], case["claim_id"]),
    )
    if (
        not saved
        or case.get("kind") != "refund_stop"
        or case["handler"] != subject.id
        or saved["asset_request_id"] != asset_request_id
        or saved["order_id"] != selection["order_id"]
        or saved["seat_id"] != selection["seat_id"]
        or saved["requester"] != selection["requester"]
        or saved["source_request_id"] != selection["request_id"]
        or saved["source_plan_hash"] != selection["source_plan_hash"]
        or saved["payment_receipt_key"] != selection["payment_receipt_key"]
        or case["selection_digest"] != digest({**selection, "reason": saved["reason"]})
        or (
            not committed
            and (
                saved["status"] != "pending_stop"
                or saved["state"] != "reserved"
                or saved["stop_receipt_key"] is not None
            )
        )
    ):
        raise ApprovalError(409, "seat_refund_stop_claim_changed")
    return saved


async def prepare_seat_stop(
    service, subject, *, case_id: str, claim_id: int, snapshot_id: str, selection: dict
):
    """Build an exact stop plan only for an existing held concrete seat."""
    case = {
        "kind": "refund_stop",
        "case_id": case_id,
        "claim_id": claim_id,
        "handler": subject.id,
        "selection": {key: value for key, value in selection.items() if key != "reason"},
        "selection_digest": digest(selection),
    }
    async with service.connection() as conn:
        await checked_seat_stop(conn, subject, case)
        args, binding = await _seat_resource(service, conn, subject, case, snapshot_id)
    return _prepared_single_seat(case, args, binding, SEAT_UNBIND)


async def verify_seat_stop(service, conn, row, plan, *, committed=False):
    case = row["snapshot"]["seat_aftercare"]
    subject = service.current_subject(row["requester"], row["tenant"])
    if subject is None or not subject.active:
        raise ApprovalError(403, "seat_aftercare_handler_changed")
    await checked_seat_stop(conn, subject, case, asset_request_id=row["id"], committed=committed)
    if not committed:
        step = plan.steps[0]
        expected, resource = await _seat_resource(
            service, conn, subject, case, step.arguments["snapshot_id"]
        )
        if expected != step.arguments or resource != row["snapshot"]["asset_bindings"][step.id]:
            raise ApprovalError(409, "seat_aftercare_contract_changed")


async def submit_seat_stop(service, subject, *, case_id, claim_id, prepared):
    """Persist and link a stop child on the authorized caller's transaction."""
    return await service.persist_seat_stop(
        subject, case_id=case_id, claim_id=claim_id, prepared=prepared
    )


async def submit_seat_rebind(service, subject, *, case_id, prepared):
    """Only the case service submits, in its confirmed case/link transaction."""
    return await service.persist_seat_rebind(subject, case_id=case_id, prepared=prepared)
