"""Read-only business projections. Writes always repeat their own authorization."""

from core.errors import ApprovalError
from core.memory.organization import ensure_active_member, managed_departments_for


async def followup_owners(conn, service, row):
    """Current qualified HR contacts, not authority inherited from an old signature."""
    from core.access_lifecycle import personnel

    qualified = []
    for candidate in service.approver_candidates():
        actor = service.current_subject(candidate.get("id"), row["tenant"])
        if not actor or not actor.active or actor.id in {row["requester"], row["person_id"]}:
            continue
        try:
            if not await ensure_active_member(conn, actor):
                continue
            member = await personnel.target(conn, actor, row["person_id"])
            await personnel.permit(conn, service, actor, member, "personnel.hr_confirm")
        except ApprovalError as exc:
            if exc.status not in {403, 404}:
                raise
            continue
        qualified.append(actor.id)
    prior = (row["hr_confirmation"] or {}).get("actor")
    return sorted(set(qualified), key=lambda value: (value != prior, value))


async def actions(conn, service, subject, row, *, full_visibility, recovery=None):
    from core.access_lifecycle import personnel

    result = {}
    own = await ensure_active_member(conn, subject)
    member = await personnel.target(conn, subject, row["person_id"])
    departments = await managed_departments_for(conn, subject)
    prep = row["preparation"] or {}
    mutable = not row["execution_id"] and row["status"] not in {
        "completed",
        "superseded",
        "cancelled",
        "returned",
    }

    async def add(name, action, applicable, *, department=None, independent=False):
        scope = {"person_id": row["person_id"], "department_id": department or row["department_id"]}
        allowed, reason = False, "not_applicable_in_current_state"
        if applicable and full_visibility:
            try:
                await personnel.permit(
                    conn,
                    service,
                    subject,
                    {**member, "department_id": scope["department_id"]},
                    action,
                )
                if independent and (
                    not own
                    or not own["is_lead"]
                    or subject.id in {row["requester"], row["person_id"]}
                ):
                    raise ApprovalError(403, "personnel_independent_manager_required")
                allowed, reason = True, None
            except ApprovalError as exc:
                if exc.status not in {403, 404}:
                    raise
                reason = exc.detail
        result[name] = {"allowed": allowed, "reason": reason, "scope": scope}

    await add("hr_confirm", "personnel.hr_confirm", mutable)
    await add("assign", "personnel.assign", mutable and "snapshot_id" in prep)
    accepted = await (
        await conn.execute(
            "SELECT resource_key FROM personnel_acceptances WHERE request_id=%s", (row["id"],)
        )
    ).fetchall()
    accepted_keys = {r["resource_key"] for r in accepted}
    await add(
        "handover_review",
        "personnel.handover_review",
        mutable and bool(prep) and set(prep.get("required_recipients", [])) <= accepted_keys,
        independent=True,
    )
    for side, department in (
        ("source", row["department_id"]),
        ("destination", row["facts"].get("target_department_id")),
    ):
        await add(
            side + "_review",
            "personnel.role_change_review",
            mutable
            and row["mode"] == "role_change"
            and bool(prep.get("role_change_templates"))
            and not prep.get(side + "_review")
            and department in departments,
            department=department,
            independent=True,
        )
    stopped = False
    if row["execution_id"]:
        source = await service.row(conn, row["execution_id"], subject)
        stopped = source["status"] in {"blocked", "cancelled", "expired", "rejected"}
    await add(
        "return_correction",
        "personnel.hr_confirm",
        (mutable or (stopped and row["status"] != "superseded"))
        and subject.id not in {row["requester"], row["person_id"]}
        and not (recovery or {}).get("execution_id"),
    )
    await add(
        "replan",
        "personnel.hr_confirm",
        row["mode"] == "role_change"
        and stopped
        and row["status"] != "superseded"
        and (
            not recovery
            or not recovery["execution_id"]
            or recovery["execution_status"] in {"blocked", "cancelled", "expired", "rejected"}
        ),
    )
    await add(
        "recovery",
        "personnel.prepare",
        row["mode"] == "role_change"
        and stopped
        and row["status"] != "superseded"
        and subject.id not in {row["requester"], row["person_id"]}
        and not (recovery or {}).get("execution_id")
        and (prep.get("manager_review") or {}).get("failure_policy")
        == "manual_receipt_bound_restore_preserve_common",
    )
    result["accept"] = {
        "allowed": mutable
        and any(r["person_id"] == subject.id for r in prep.get("recipients", [])),
        "reason": None if mutable else "not_applicable_in_current_state",
        "scope": {
            "resource_keys": [
                r["system"] + "/" + r["resource_id"]
                for r in prep.get("recipients", [])
                if r["person_id"] == subject.id
            ]
        },
    }
    result["cancel"] = {
        "allowed": mutable and row["requester"] == subject.id,
        "reason": None if mutable else "execution_started_or_terminal",
        "scope": {"request_id": row["id"]},
    }
    return result, accepted_keys


async def inventory_summary(conn, row, *, full_visibility):
    if not full_visibility:
        return []
    snapshot_id = (row["preparation"] or {}).get("snapshot_id")
    if not snapshot_id:
        observation = await (
            await conn.execute(
                "SELECT summary->>'snapshot_id' AS snapshot_id FROM personnel_events "
                "WHERE request_id=%s AND status='inventory_incomplete' ORDER BY id DESC LIMIT 1",
                (row["id"],),
            )
        ).fetchone()
        snapshot_id = observation["snapshot_id"] if observation else None
    snapshot = (
        await (
            await conn.execute(
                "SELECT id,result,updated_at FROM asset_inventory_snapshots "
                "WHERE id=%s AND tenant=%s AND person_id=%s",
                (snapshot_id, row["tenant"], row["person_id"]),
            )
        ).fetchone()
        if snapshot_id
        else None
    )
    systems = (snapshot or {}).get("result", {}).get("systems", {})
    result = []
    for system in ("identity", "code", "ticket", "money"):
        observed = systems.get(system)
        status = "not_started"
        if observed:
            if observed.get("complete"):
                status = "complete" if observed.get("items") else "empty"
            elif observed.get("status") in {"forbidden", "denied", "unauthorized"}:
                status = "forbidden"
            elif observed.get("error"):
                status = "failed"
            else:
                status = "incomplete"
        result.append(
            {
                "system": system,
                "status": status,
                "count": len(observed["items"]) if observed and observed.get("complete") else None,
                "snapshot_id": str(snapshot["id"]) if snapshot else None,
                "version": observed.get("version") if observed else None,
                "observed_at": observed.get("observed_at") if observed else None,
            }
        )
    return result
