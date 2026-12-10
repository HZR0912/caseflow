"""Append-only procurement draft history; all writes use the caller's connection."""

from dataclasses import dataclass

from core.assistant.restore_rules import line_number, reuse_mode
from core.errors import ApprovalError
from core.graph.approval_service import digest
from core.memory.organization import ensure_active_member

RESTORE = "procurement_draft_restore"
RESTORED = "procurement_draft_restored"
FIRST_REQUIRED = "assistant_procurement_first_request_required"


@dataclass(frozen=True)
class Branch:
    version: int = 0
    next_line_seq: int = 1


async def latest_operation_event(conn, sid, kind, version):
    return await (
        await conn.execute(
            "SELECT data FROM assistant_events WHERE session_id=%s AND kind=%s "
            "AND (data->>'version')::bigint<=%s ORDER BY cursor DESC LIMIT 1",
            (sid, kind, version),
        )
    ).fetchone()


async def active_branch(conn, sid, version):
    event = await latest_operation_event(conn, sid, RESTORED, version)
    return Branch(event["data"]["version"], event["data"]["next_line_seq"]) if event else Branch()


def sequence(state):
    """Recognize both numbered modern lines and legacy states without a counter."""
    seq = state.get("next_line_seq", 1)
    seq = seq if type(seq) is int and seq > 0 else 1
    return max(
        seq,
        *(
            line_number(line.get("line_id")) + 1
            for record in (state, state.get("pending_line") or {}, state.get("draft") or {})
            for line in (record, *(record.get("lines") or []))
        ),
    )


def carry_branch(state, prior, branch):
    if not branch.version:
        return state
    return {
        **state,
        "branch_epoch": branch.version,
        "next_line_seq": max(branch.next_line_seq, sequence(prior), sequence(state)),
    }


def demand_signature(state):
    """Compare demand, not reply text, evidence, line IDs or workspace bookkeeping."""
    draft = state.get("draft") or {}
    lines = state.get("lines") or draft.get("lines") or ([state] if state.get("item_id") else [])
    purpose = state.get("purpose") or draft.get("purpose") or None
    pending = state.get("pending_line")
    if pending and not any(not line.get("item_id") for line in lines):
        lines = [*lines, pending]
    if not (lines or purpose or state.get("quantity_pending")):
        return None
    return (
        tuple(
            (
                line.get("item_id"),
                line.get("quantity"),
                tuple(sorted(set(line.get("assignee_ids") or ()))),
                reuse_mode(line),
            )
            for line in lines
        ),
        purpose,
        state.get("budget_cents"),
        bool(state.get("deferred_assignment")),
    )


def snapshot(payload):
    state = payload.get("requirement_state")
    if not isinstance(state, dict):
        return None
    if payload.get("operation_kind") == RESTORE:
        return state
    draft = state.get("draft") or {}
    if payload.get("revision_draft") or draft.get("revision_of") or state.get("revision_of"):
        return None
    return state if demand_signature(state) is not None else None


def restore_metadata(turns, branch, *, truncated, eligible):
    initial = {"initial": True}
    if not eligible:
        return {"restore_targets": [], "undo_restore_target": None}
    targets = [{"target": initial, "version": 0}]
    previous, prior_signature = (None if truncated else initial), None
    undo = None
    for row, payload in turns:
        in_branch = row["version"] >= branch.version
        state = snapshot(payload)
        if state is None:
            continue
        target = {"turn_key": str(row["turn_key"])}
        signature = demand_signature(state)
        # A restore is a new starting snapshot, not an edit that can be undone into
        # the abandoned branch by the one-click undo control.
        if payload.get("operation_kind") == RESTORE:
            if in_branch:
                previous, prior_signature, undo = target, signature, None
            targets.append({"target": target, "version": row["version"]})
            continue
        if signature != prior_signature:
            targets.append({"target": target, "version": row["version"]})
            if in_branch:
                undo = previous
            previous, prior_signature = target, signature
    return {"restore_targets": targets, "undo_restore_target": undo}


async def active_requirement(service, conn, subject, sid, version):
    branch = await active_branch(conn, sid, version)
    latest = await (
        await conn.execute(
            "SELECT content FROM assistant_turns WHERE session_id=%s AND version BETWEEN %s AND %s "
            "ORDER BY version DESC LIMIT 1",
            (sid, branch.version, version),
        )
    ).fetchone()
    state = (
        service.open(subject, sid, latest["content"]).get("requirement_state", {}) if latest else {}
    )
    return carry_branch(state, {}, branch)


async def submission_refs(conn, sid):
    rows = await (
        await conn.execute(
            "SELECT request_kind,request_id,proposal_digest,business_key FROM "
            "assistant_submissions WHERE session_id=%s ORDER BY created_at",
            (sid,),
        )
    ).fetchall()
    return [
        {
            "business_key": str(r["business_key"]),
            "proposal_digest": r["proposal_digest"],
            "request_ref": {"kind": r["request_kind"], "id": r["request_id"]},
        }
        for r in rows
    ]


async def has_submission(conn, sid):
    return bool(
        await (
            await conn.execute(
                "SELECT 1 FROM assistant_submissions WHERE session_id=%s LIMIT 1", (sid,)
            )
        ).fetchone()
    )


async def is_batch(conn, sid):
    return bool(
        await (
            await conn.execute(
                "SELECT 1 FROM assistant_onboarding_batches "
                "WHERE session_id=%s OR demand_session_id=%s "
                "UNION ALL SELECT 1 FROM assistant_onboarding_batch_members "
                "WHERE session_id=%s LIMIT 1",
                (sid, sid, sid),
            )
        ).fetchone()
    )


async def find_turn(conn, sid, key):
    return await (
        await conn.execute(
            "SELECT * FROM assistant_turns WHERE session_id=%s AND turn_key=%s", (sid, key)
        )
    ).fetchone()


async def admit_procurement(service, subject):
    from apps.api.workspace import PROCUREMENT_POLICY_UNAVAILABLE, procurement_create_decision

    # The same membership and OPA action as Conversations.admit, preserving a
    # degraded procurement decision without probing unrelated permissions.
    async with service.approvals.connection() as conn:
        if not await ensure_active_member(conn, subject):
            raise ApprovalError(403, "assistant_org_membership_required")
    decision = await procurement_create_decision(subject, service.approvals)
    if decision.degraded:
        raise ApprovalError(503, PROCUREMENT_POLICY_UNAVAILABLE)
    if not decision.allow:
        raise ApprovalError(403, "assistant_business_scope_revoked")


async def restore(service, subject, sid, key, body):
    from core.assistant.restore_rules import current_roster, rebuild_requirement_state

    selector = body.target.model_dump(mode="json")
    fingerprint = digest(
        {"op": RESTORE, "expected_version": body.expected_version, "target": selector}
    )
    async with service.approvals.connection() as conn:
        await service.row(conn, subject, sid)
    await admit_procurement(service, subject)
    async with (
        service.approvals.session("assistant:" + sid, wait_for_lock=True) as (conn, _),
        conn.transaction(),
    ):
        row = await service.row(conn, subject, sid, lock=True)
        if row["business_type"] != "procurement" or await is_batch(conn, sid):
            raise ApprovalError(409, FIRST_REQUIRED)
        bound = service.on_connection(conn)
        await admit_procurement(bound, subject)
        if saved := await find_turn(conn, sid, key):
            content = service.open(subject, sid, saved["content"])
            if saved["input_hash"] != fingerprint or content.get("operation_kind") != RESTORE:
                raise ApprovalError(409, "assistant_operation_key_conflict")
            event = await (
                await conn.execute(
                    "SELECT cursor FROM assistant_events WHERE session_id=%s AND kind=%s "
                    "AND data->>'turn_key'=%s AND (data->>'version')::bigint=%s",
                    (sid, RESTORED, key, saved["version"]),
                )
            ).fetchone()
            if not event:
                raise ApprovalError(409, "assistant_restore_snapshot_unavailable")
            return receipt(key, saved["version"], event["cursor"], replayed=True)
        if await has_submission(conn, sid):
            raise ApprovalError(409, FIRST_REQUIRED)
        service.version(row, body.expected_version)
        target = {}
        source = selector.get("turn_key")
        if source:
            selected = await find_turn(conn, sid, source)
            if not selected:
                raise ApprovalError(404, "assistant_restore_target_not_found")
            target = snapshot(service.open(subject, sid, selected["content"]))
            if target is None:
                raise ApprovalError(409, "assistant_restore_snapshot_unavailable")
        states = await (
            await conn.execute(
                "SELECT content FROM assistant_turns WHERE session_id=%s ORDER BY version DESC",
                (sid,),
            )
        ).fetchall()
        current = {}
        branch = await active_branch(conn, sid, row["version"])
        high_water = branch.next_line_seq
        for index, entry in enumerate(states):
            state = service.open(subject, sid, entry["content"]).get("requirement_state") or {}
            if index == 0:
                current = state
            high_water = max(high_water, sequence(state))
        roster = await current_roster(subject, bound.approvals)
        version = row["version"] + 1
        state = rebuild_requirement_state(
            current=current, target=target, roster=roster, next_line_seq=high_water
        )
        state = carry_branch(state, current, Branch(version, high_water))
        payload = {
            "content": "还原采购需求" if source else "重置采购需求",
            "facts": {},
            "operation_kind": RESTORE,
            "source_turn": source,
            "branch_epoch": version,
            "requirement_state": state,
        }
        await conn.execute(
            "INSERT INTO assistant_turns(session_id,turn_key,input_hash,version,content) "
            "VALUES(%s,%s,%s,%s,%s)",
            (sid, key, fingerprint, version, service.seal(subject, sid, payload)),
        )
        await conn.execute(
            "UPDATE memory_sessions SET version=%s,current_revision=NULL,"
            "procurement_budget_summary=NULL WHERE id=%s",
            (version, sid),
        )
        cursor = await service.event(
            conn,
            sid,
            RESTORED,
            {"turn_key": key, "version": version, "next_line_seq": state["next_line_seq"]},
        )
        return receipt(key, version, cursor, replayed=False)


def receipt(key, version, cursor, *, replayed):
    return {
        "turn_key": key,
        "version": version,
        "current_revision": None,
        "event_cursor": cursor,
        "replayed": replayed,
    }
