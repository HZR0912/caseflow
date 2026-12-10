"""Conversation-local successor draft tombstones. Original procurement remains authoritative."""

from datetime import UTC, datetime

from pydantic import ValidationError

from core.assistant import draft_history
from core.assistant.procurement_draft import Draft
from core.errors import ApprovalError
from core.graph.approval_service import digest

DISCARD = "procurement_successor_draft_discard"
DISCARDED = "procurement_successor_draft_discarded"
NOT_DISCARDABLE = "assistant_successor_not_discardable"
CHANGED = "assistant_successor_draft_changed"


def saved_candidate(payload):
    """A structured save or a server-generated revision turn establishes identity."""
    state = payload.get("requirement_state") or {}
    facts = payload.get("facts") or {}
    saved = state.get("draft") or {}
    raw = facts.get("procurement_draft")
    if raw is not None:
        try:
            saved = Draft.model_validate_json(raw).model_dump(mode="json")
        except ValidationError:
            return None
    revision = payload.get("revision_draft") or {}
    if revision:
        source = revision.get("parent_id")
        proof = revision.get("payment_proof")
    else:
        source = saved.get("revision_of")
        proof = saved.get("payment_proof")
    if not source:
        return None
    return {
        "source_request_id": source,
        "payment_proof": proof,
        "correction_id": payload.get("correction_id") or saved.get("correction_id"),
    }


async def latest_tombstone(conn, sid, version):
    event = await draft_history.latest_operation_event(conn, sid, DISCARDED, version)
    return event["data"] if event else {}


async def active(service, conn, subject, sid, row, refs, tombstone):
    if not refs:
        return None
    sources = {ref["request_ref"]["id"] for ref in refs if ref["request_ref"]["kind"] == "approval"}
    # Do not let the recent display limit or an arbitrary number of progress questions
    # change the draft's identity. Stop at the latest discarded branch boundary.
    async with conn.transaction(), conn.cursor(name="assistant_successor_turns") as cursor:
        await cursor.execute(
            "SELECT turn_key,version,content FROM assistant_turns WHERE session_id=%s "
            "AND version BETWEEN %s AND %s ORDER BY version DESC",
            (sid, tombstone.get("version", 0), row["version"]),
        )
        candidate = None
        baseline = None
        for_legacy = None
        async for turn in cursor:
            payload = service.open(subject, sid, turn["content"])
            if payload.get("procurement_read_only"):
                continue
            if payload.get("separate_demand") and not candidate:
                return None
            state = payload.get("requirement_state") or {}
            saved = saved_candidate(payload)
            # Legacy read-only follow-ups copied the entire requirement_state.
            explicit = payload.get("revision_draft") or "procurement_draft" in payload.get(
                "facts", {}
            )
            if saved and saved["source_request_id"] not in sources:
                saved = None
            if saved and not explicit and payload.get("procurement_reply"):
                for_legacy = (turn, saved)
                continue
            if candidate is None and saved:
                candidate = {
                    **saved,
                    "draft_turn_key": str(turn["turn_key"]),
                    "draft_version": turn["version"],
                }
            elif candidate and not saved:
                baseline = state
                break
        if not candidate and for_legacy:
            turn, saved = for_legacy
            candidate = {
                **saved,
                "draft_turn_key": str(turn["turn_key"]),
                "draft_version": turn["version"],
            }
    if not candidate:
        return None
    candidate.update(proposal_revision=None, baseline=baseline or {})
    if row["current_revision"] is not None:
        proposal = await service.proposal_row(conn, sid, row["current_revision"])
        payload = service.open(subject, sid, proposal["payload"])
        request = payload["request"]
        bound_key = payload.get("successor_draft_turn_key")
        if (
            request.get("revision_of") == candidate["source_request_id"]
            and proposal["source_version"] >= candidate["draft_version"]
            and (
                bound_key == candidate["draft_turn_key"]
                or (
                    bound_key is None and request.get("payment_proof") == candidate["payment_proof"]
                )
            )
            and not request.get("allocation_order_id")
        ):
            cid = payload.get("correction_id")
            if candidate["correction_id"] and cid != candidate["correction_id"]:
                return None
            candidate.update(
                correction_id=cid or candidate["correction_id"],
                proposal_revision=proposal["revision"],
                proposal_expires=proposal["expires_at"],
            )
    return candidate


def public(candidate):
    if not candidate:
        return None
    return {
        key: candidate[key]
        for key in (
            "draft_turn_key",
            "draft_version",
            "source_request_id",
            "correction_id",
            "proposal_revision",
        )
    }


def standalone(row):
    snapshot = row["snapshot"]
    procurement = snapshot.get("procurement")
    return bool(
        procurement
        and not snapshot.get("onboarding_p5")
        and not (procurement.get("refund") or procurement.get("allocation_order_id"))
    )


async def check_source(conn, approvals, subject, source_id, *, lock=False):
    row = await (
        await conn.execute(
            "SELECT * FROM approval_requests WHERE id=%s AND tenant=%s"
            + (" FOR UPDATE" if lock else ""),
            (source_id, subject.tenant),
        )
    ).fetchone()
    if not row or row["requester"] != subject.id or not standalone(row):
        raise ApprovalError(409, NOT_DISCARDABLE)
    await approvals.readable(row, subject, conn=conn)
    return row


async def formal_successor(conn, approvals, subject, source, correction):
    rows = await (
        await conn.execute(
            "SELECT a.* FROM procurement_operations o JOIN procurement_revisions r "
            "ON r.tenant=o.tenant AND r.parent_request_id=o.parent_request_id "
            "AND r.request_id=o.result_request_id JOIN approval_requests a "
            "ON a.tenant=o.tenant AND a.id=o.result_request_id "
            "WHERE o.tenant=%s AND o.requester=%s AND o.kind='revise' AND o.parent_request_id=%s "
            "AND r.reason='requester_confirmed_new_quote_and_plan' ORDER BY a.created_at",
            (subject.tenant, subject.id, source["id"]),
        )
    ).fetchall()
    formal = [row for row in rows if standalone(row) and row["requester"] == subject.id]
    if (
        correction
        and correction["result_id"]
        and not any(row["id"] == correction["result_id"] for row in formal)
    ):
        raise ApprovalError(409, NOT_DISCARDABLE)
    if not formal:
        return
    exc = ApprovalError(409, "assistant_successor_already_submitted")
    if len(formal) == 1:
        try:
            await approvals.readable(formal[0], subject, conn=conn)
        except ApprovalError as denied:
            if denied.status not in (403, 404):
                raise
        else:
            exc.assistant_request_ref = {"kind": "approval", "id": formal[0]["id"]}
    raise exc


async def correction_row(conn, subject, source, correction_id, *, lock=False):
    if not correction_id:
        return None
    corr = await (
        await conn.execute(
            "SELECT * FROM workspace_corrections WHERE tenant=%s AND id=%s"
            + (" FOR UPDATE" if lock else ""),
            (subject.tenant, correction_id),
        )
    ).fetchone()
    if not corr or (
        corr["requester"],
        corr["source_kind"],
        corr["source_id"],
        corr["business_type"],
        corr["source_version"],
    ) != (subject.id, "approval", source["id"], "procurement", source["plan_hash"]):
        raise ApprovalError(409, NOT_DISCARDABLE)
    return corr


def clear_successor(state):
    return {
        k: v
        for k, v in state.items()
        if k not in {"revision_of", "revision_draft", "payment_proof", "correction_id"}
        and not (k == "draft" and v.get("revision_of"))
    }


def require_active_draft(saved, candidate):
    if (
        not candidate
        or saved.revision_of != candidate["source_request_id"]
        or saved.payment_proof != candidate["payment_proof"]
    ):
        raise ApprovalError(409, CHANGED)


def require_active_proposal(candidate, request, correction_id, *, binding=None):
    if (
        not candidate
        or request.get("revision_of") != candidate["source_request_id"]
        or request.get("allocation_order_id")
        or request.get("payment_proof") != candidate["payment_proof"]
        or (candidate["correction_id"] and correction_id != candidate["correction_id"])
        or (binding is not None and binding != candidate["draft_turn_key"])
    ):
        raise ApprovalError(409, CHANGED)


async def discard(service, subject, sid, key, body):
    draft_key = str(body.draft_turn_key)
    fingerprint = digest(
        {"op": DISCARD, "expected_version": body.expected_version, "draft_turn_key": draft_key}
    )
    async with service.approvals.connection() as conn:
        await service.row(conn, subject, sid)
    await draft_history.admit_procurement(service, subject)
    async with (
        service.approvals.session("assistant:" + sid, wait_for_lock=True) as (conn, _),
        conn.transaction(),
    ):
        row = await service.row(conn, subject, sid, lock=True)
        if row["business_type"] != "procurement" or await draft_history.is_batch(conn, sid):
            raise ApprovalError(409, NOT_DISCARDABLE)
        bound = service.on_connection(conn)
        await draft_history.admit_procurement(bound, subject)
        if saved := await draft_history.find_turn(conn, sid, key):
            content = service.open(subject, sid, saved["content"])
            if saved["input_hash"] != fingerprint or content.get("operation_kind") != DISCARD:
                raise ApprovalError(409, "assistant_operation_key_conflict")
            event = await (
                await conn.execute(
                    "SELECT cursor,data FROM assistant_events WHERE session_id=%s AND kind=%s "
                    "AND data->>'turn_key'=%s AND (data->>'version')::bigint=%s",
                    (sid, DISCARDED, key, saved["version"]),
                )
            ).fetchone()
            if not event:
                raise ApprovalError(409, CHANGED)
            return result(
                key, saved["version"], event["data"]["current_revision"], event["cursor"], True
            )
        service.version(row, body.expected_version)
        target = await draft_history.find_turn(conn, sid, draft_key)
        if not target:
            raise ApprovalError(409, CHANGED)
        target_payload = service.open(subject, sid, target["content"])
        if not saved_candidate(target_payload):
            raise ApprovalError(409, NOT_DISCARDABLE)
        refs = await draft_history.submission_refs(conn, sid)
        if not refs:
            raise ApprovalError(409, NOT_DISCARDABLE)
        tombstone = await latest_tombstone(conn, sid, row["version"])
        candidate = await active(service, conn, subject, sid, row, refs, tombstone)
        if not candidate or candidate["draft_turn_key"] != draft_key:
            raise ApprovalError(409, CHANGED)
        if candidate.get("proposal_expires", datetime.max.replace(tzinfo=UTC)) <= datetime.now(UTC):
            raise ApprovalError(409, CHANGED)
        # Mirror the original writer's row order without taking any original advisory lock.
        source = await check_source(
            conn, bound.approvals, subject, candidate["source_request_id"], lock=True
        )
        correction = await correction_row(
            conn, subject, source, candidate["correction_id"], lock=True
        )
        await formal_successor(conn, bound.approvals, subject, source, correction)
        next_version = row["version"] + 1
        revision = row["current_revision"]
        if revision == candidate["proposal_revision"]:
            revision = None
        state = clear_successor(candidate["baseline"])
        payload = {
            "content": "已放弃本会话的采购修订草稿",
            "facts": {},
            "operation_kind": DISCARD,
            "source_turn": draft_key,
            "requirement_state": state,
            "source_request_id": source["id"],
            "correction_id": candidate["correction_id"],
        }
        await conn.execute(
            "INSERT INTO assistant_turns(session_id,turn_key,input_hash,version,content) "
            "VALUES(%s,%s,%s,%s,%s)",
            (sid, key, fingerprint, next_version, service.seal(subject, sid, payload)),
        )
        await conn.execute(
            "UPDATE memory_sessions SET version=%s,current_revision=%s WHERE id=%s",
            (next_version, revision, sid),
        )
        cursor = await service.event(
            conn,
            sid,
            DISCARDED,
            {
                "turn_key": key,
                "version": next_version,
                "current_revision": revision,
                "source_request_id": source["id"],
            },
        )
        return result(key, next_version, revision, cursor, False)


def result(key, version, revision, cursor, replayed):
    return {
        "turn_key": key,
        "version": version,
        "current_revision": revision,
        "event_cursor": cursor,
        "replayed": replayed,
    }
