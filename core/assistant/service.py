"""One session identity, append-only proposals and atomic original-business submission."""

import json
import re
from datetime import UTC, datetime, timedelta
from functools import partial
from uuid import NAMESPACE_URL, uuid5

import psycopg
from cryptography.fernet import InvalidToken
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from core.assistant import (
    aftercare_classifier,
    draft_history,
    model_trace,
    procurement_conversation,
    procurement_draft,
    procurement_line_edit,
    submitted_procurement,
    successor_discard,
)
from core.assistant.model import bind_thinking_mode
from core.errors import ApprovalError
from core.graph.approval_service import digest
from core.graph.workflow import Redactor
from core.memory.organization import ensure_active_member, managed_departments_for
from core.memory.service import MemoryService
from core.memory.sessions import SessionService


class Conversations:
    def __init__(self, approvals, adapters=None):
        self.approvals, self.adapters = approvals, adapters
        self.legacy = SessionService(MemoryService(approvals))

    def on_connection(self, conn):
        return Conversations(self.approvals.on_connection(conn), self.adapters)

    async def capabilities(self, subject):
        from apps.api.workspace import capabilities

        result = await capabilities(subject, self.approvals)
        if not result["member_active"]:
            raise ApprovalError(403, "assistant_org_membership_required")
        return result["businesses"]

    @staticmethod
    def public_request(value):
        if isinstance(value, dict):
            return {
                k: Conversations.public_request(v)
                for k, v in value.items()
                if k not in {"quote", "auto_confirmation", "confirmed_plan_digest"}
            }
        if isinstance(value, list):
            return [Conversations.public_request(v) for v in value]
        return value

    async def admit(self, subject, business):
        if not (await self.capabilities(subject))[business]["can_start"]:
            raise ApprovalError(403, "assistant_business_scope_revoked")

    async def scope(self, conn, subject):
        member = await ensure_active_member(conn, subject)
        managed = await managed_departments_for(conn, subject)
        version = await (
            await conn.execute(
                "SELECT version FROM org_versions WHERE tenant=%s", (subject.tenant,)
            )
        ).fetchone()
        # Private prose cannot be reliably field-clipped after a scope change.
        return digest(
            {
                "subject": subject.model_dump(mode="json"),
                "member": member,
                "managed": sorted(managed),
                "organization": version,
            }
        )

    def seal(self, subject, sid, data):
        return self.legacy.seal(subject, sid, data)

    def open(self, subject, sid, value):
        try:
            data = json.loads(self.legacy.cipher().decrypt(value.encode()))
            if (data["tenant"], data["owner"], data["session"]) != (
                subject.tenant,
                subject.id,
                sid,
            ):
                raise ValueError("binding")
            return data["facts"]
        except (InvalidToken, ValueError, KeyError, TypeError) as exc:
            raise ApprovalError(409, "assistant_payload_invalid") from exc

    @staticmethod
    def safe(value):
        encoded = json.dumps(value, ensure_ascii=False)
        if re.search(
            r"(?i)(bearer\s+|sk-[A-Za-z0-9]{8}|-----BEGIN|api[_ -]?key|password|密码|密钥)", encoded
        ):
            raise ApprovalError(422, "assistant_secret_input_forbidden")
        return Redactor(encoded).clean(value)

    async def row(self, conn, subject, sid, *, lock=False, allow_deleted=False):
        row = await (
            await conn.execute(
                "SELECT * FROM memory_sessions WHERE id=%s AND tenant=%s AND owner_id=%s"
                + (" FOR UPDATE" if lock else ""),
                (sid, subject.tenant, subject.id),
            )
        ).fetchone()
        if not row:
            raise ApprovalError(404, "assistant_conversation_not_found")
        if row["kind"] != "business_conversation_v2":
            raise ApprovalError(409, "memory_session_protocol_mismatch")
        if not allow_deleted and (row["deleted_at"] or row["expires_at"] <= datetime.now(UTC)):
            raise ApprovalError(410, "assistant_conversation_gone")
        if not allow_deleted and row["scope_digest"] != await self.scope(conn, subject):
            raise ApprovalError(403, "assistant_history_scope_changed_start_new_conversation")
        return row

    async def erase(self, conn, sid):
        # Submission proof is deliberately not an FK child of removable content.
        for table in (
            "assistant_followup_explanations",
            "assistant_runs",
            "assistant_confirmations",
            "assistant_proposals",
            "assistant_turns",
            "assistant_events",
        ):
            await conn.execute(f"DELETE FROM {table} WHERE session_id=%s", (sid,))
        await conn.execute(
            "UPDATE memory_sessions SET deleted_at=COALESCE(deleted_at,now()), "
            "current_revision=NULL, procurement_budget_summary=NULL WHERE id=%s",
            (sid,),
        )

    async def cleanup(self, subject):
        async with self.approvals.connection() as conn, conn.transaction():
            rows = await (
                await conn.execute(
                    "SELECT id FROM memory_sessions WHERE tenant=%s AND owner_id=%s AND "
                    "kind='business_conversation_v2' AND deleted_at IS NULL AND "
                    "expires_at<=now() FOR UPDATE",
                    (subject.tenant, subject.id),
                )
            ).fetchall()
            for row in rows:
                await self.erase(conn, str(row["id"]))

    @staticmethod
    def summary(row):
        return {
            "id": str(row["id"]),
            "business_type": row["business_type"],
            "version": row["version"],
            "current_revision": row["current_revision"],
            "event_cursor": row["event_cursor"],
            "expires_at": row["expires_at"].isoformat(),
        }

    async def cleanup_expired(self, limit=100):
        """Bounded worker maintenance, including owners who never return."""
        async with self.approvals.connection() as conn, conn.transaction():
            rows = await (
                await conn.execute(
                    "SELECT id FROM memory_sessions WHERE kind='business_conversation_v2' "
                    "AND deleted_at IS NULL AND expires_at<=now() ORDER BY id "
                    "LIMIT %s FOR UPDATE SKIP LOCKED",
                    (limit,),
                )
            ).fetchall()
            for row in rows:
                await self.erase(conn, str(row["id"]))
            return len(rows)

    async def event(self, conn, sid, kind, data):
        cursor = await (
            await conn.execute(
                "UPDATE memory_sessions SET event_cursor=event_cursor+1 WHERE id=%s "
                "RETURNING event_cursor",
                (sid,),
            )
        ).fetchone()
        await conn.execute(
            "INSERT INTO assistant_events(session_id,cursor,kind,data) VALUES(%s,%s,%s,%s)",
            (sid, cursor["event_cursor"], kind, Jsonb(data)),
        )
        return cursor["event_cursor"]

    async def create(self, subject, business, key, *, check_intake=None):
        await self.admit(subject, business)
        self.legacy.cipher()
        sid = str(
            uuid5(NAMESPACE_URL, json.dumps(["assistant-v2", subject.tenant, subject.id, key]))
        )
        async with (
            self.approvals.session("assistant:" + sid, wait_for_lock=True) as (conn, _),
            conn.transaction(),
        ):
            if (
                check_intake
                and not await (
                    await conn.execute("SELECT id FROM memory_sessions WHERE id=%s", (sid,))
                ).fetchone()
            ):
                await check_intake(conn)
            await conn.execute(
                "INSERT INTO "
                "memory_sessions(id,tenant,owner_id,kind,business_type,creation_key,"
                "expires_at,scope_digest) "
                "VALUES(%s,%s,%s,'business_conversation_v2',%s,%s,%s,%s) ON CONFLICT(id) "
                "DO NOTHING",
                (
                    sid,
                    subject.tenant,
                    subject.id,
                    business,
                    key,
                    datetime.now(UTC) + timedelta(days=30),
                    await self.scope(conn, subject),
                ),
            )
            row = await self.row(conn, subject, sid, lock=True)
            if row["business_type"] != business:
                raise ApprovalError(409, "assistant_creation_key_conflict")
            return self.summary(row)

    async def listing(self, subject, after=None, limit=30):
        allowed = await self.capabilities(subject)
        await self.cleanup(subject)
        async with self.approvals.connection() as conn:
            scope = await self.scope(conn, subject)
            rows = await (
                await conn.execute(
                    "SELECT * FROM memory_sessions WHERE tenant=%s AND owner_id=%s AND "
                    "kind='business_conversation_v2' AND deleted_at IS NULL AND "
                    "expires_at>now() AND business_type=ANY(%s) AND scope_digest=%s AND "
                    "(%s::uuid IS NULL OR id>%s::uuid) ORDER BY id LIMIT %s",
                    (
                        subject.tenant,
                        subject.id,
                        [b for b, c in allowed.items() if c["can_start"]],
                        scope,
                        after,
                        after,
                        limit + 1,
                    ),
                )
            ).fetchall()
        return {
            "items": [self.summary(r) for r in rows[:limit]],
            "next_cursor": str(rows[limit - 1]["id"]) if len(rows) > limit else None,
        }

    def turn_content(self, subject, sid, sealed, *, business_context=False):
        turn = self.open(subject, sid, sealed)
        turn.pop("project_line_ids", None)
        if business_context:
            turn["content"] = turn.pop("selected_content", turn["content"])
        return turn

    async def get(self, subject, sid, *, business_context=False):
        await self.cleanup(subject)
        async with self.approvals.connection() as conn:
            row = await self.row(conn, subject, sid)
            await self.admit(subject, row["business_type"])
            is_procurement = row["business_type"] == "procurement"
            branch = (
                await draft_history.active_branch(conn, sid, row["version"])
                if is_procurement
                else draft_history.Branch()
            )
            # Bound the turn read by the observed row version under READ COMMITTED.
            turns = await (
                await conn.execute(
                    "SELECT * FROM assistant_turns WHERE session_id=%s AND version<=%s "
                    "ORDER BY version DESC LIMIT 51",
                    (sid, row["version"]),
                )
            ).fetchall()
            truncated = len(turns) > 50
            turns = turns[:50]
            refs = await draft_history.submission_refs(conn, sid)
            batch = is_procurement and await draft_history.is_batch(conn, sid)
            eligible = is_procurement and not refs and not batch
            tombstone = (
                await successor_discard.latest_tombstone(conn, sid, row["version"])
                if is_procurement
                else {}
            )
            successor = (
                await successor_discard.active(self, conn, subject, sid, row, refs, tombstone)
                if is_procurement and refs and not batch
                else None
            )
            history = await (
                await conn.execute(
                    "SELECT revision,digest,source_version,created_at FROM assistant_proposals "
                    "WHERE session_id=%s ORDER BY revision",
                    (sid,),
                )
            ).fetchall()
            latest_run = await (
                await conn.execute(
                    "SELECT turn_key,source_version,status FROM assistant_runs WHERE session_id=%s "
                    "ORDER BY created_at DESC LIMIT 1",
                    (sid,),
                )
            ).fetchone()
            summaries = []
            runs = await (
                await conn.execute(
                    "SELECT turn_key,payload FROM assistant_runs WHERE session_id=%s "
                    "AND turn_key=ANY(%s) ORDER BY source_version",
                    (sid, [t["turn_key"] for t in turns]),
                )
            ).fetchall()
            for run in runs:
                payload = self.open(subject, sid, run["payload"]) if run["payload"] else {}
                explanation = payload.get("explanation")
                if explanation:
                    summaries.append(
                        {
                            "turn_key": str(run["turn_key"]),
                            "kind": explanation["kind"],
                            "summary": explanation["summary"],
                        }
                    )
            decoded = [
                (
                    t,
                    self.turn_content(
                        subject, sid, t["content"], business_context=business_context
                    ),
                )
                for t in reversed(turns)
            ]
            history_turns = [
                {
                    "turn_key": str(t["turn_key"]),
                    "version": t["version"],
                    "created_at": t["created_at"].isoformat(),
                    **payload,
                }
                for t, payload in decoded
            ]
            successor_boundary = tombstone.get("version", 0)
            active_turns = [
                t for t in history_turns if t["version"] >= max(branch.version, successor_boundary)
            ]
            if successor and not any(
                t["turn_key"] == successor["draft_turn_key"] for t in active_turns
            ):
                anchor = await draft_history.find_turn(conn, sid, successor["draft_turn_key"])
                if anchor and anchor["version"] >= max(branch.version, successor_boundary):
                    active_turns.insert(
                        0,
                        {
                            "turn_key": successor["draft_turn_key"],
                            "version": anchor["version"],
                            "created_at": anchor["created_at"].isoformat(),
                            **self.turn_content(
                                subject, sid, anchor["content"], business_context=business_context
                            ),
                        },
                    )
            if latest_run and latest_run["source_version"] != row["version"]:
                latest_run["status"] = "stale"
            procurement = {}
            if is_procurement:
                state = active_turns[-1].get("requirement_state", {}) if active_turns else {}
                state = draft_history.carry_branch(state, {}, branch)
                line_edit_allowed = procurement_line_edit.allowed(
                    state, branch=branch.version, batch=batch, submitted=bool(refs)
                )
                procurement = {
                    "requirement_state": procurement_line_edit.numbered(state)
                    if line_edit_allowed
                    else state,
                    "line_edit_allowed": line_edit_allowed,
                    "active_since_version": branch.version,
                    "successor_discarded_since_version": successor_boundary,
                    "active_successor": successor_discard.public(successor),
                    **draft_history.restore_metadata(
                        decoded, branch, truncated=truncated, eligible=eligible
                    ),
                }
            return {
                **self.summary(row),
                **procurement,
                "summaries": summaries,
                "latest_run": {**latest_run, "turn_key": str(latest_run["turn_key"])}
                if latest_run
                else None,
                "proposals": history,
                "turns": history_turns,
                "active_turns": active_turns,
                "submissions": refs,
            }

    async def investigate_procurement(self, subject, text, view, request, model):
        from core.assistant.procurement_interpreter import ConversationalOp, TurnProposal
        from core.graph.investigation_subgraph import InvestigationResult, run_investigation
        from core.graph.readonly_tools import ReadonlyToolBundle, ReadonlyToolContext

        if request is None or model is None:
            return InvestigationResult(
                proposal=TurnProposal(
                    schema_version=2, ops=[ConversationalOp(op="clarify_needed")]
                ),
                reply=None,
                condition_trace=[],
                evidence_refs=[],
                preconditions=[],
                budget_exhausted=False,
                budget_reason=None,
                guardrail_violations=["investigation_unavailable"],
                usage={},
            )
        return await run_investigation(
            text=text,
            prior_state=view.get("requirement_state") or {},
            scoreboard=procurement_conversation.interpreter_scoreboard(view),
            recent_turns=procurement_conversation.recent_turns_summary(view),
            bundle=ReadonlyToolBundle(
                ReadonlyToolContext(request=request, subject=subject, approvals=self.approvals)
            ),
            model=model,
        )

    async def turn(
        self,
        subject,
        sid,
        body,
        *,
        interpreter_model=None,
        aftercare_model=None,
        settings=None,
        request=None,
    ):
        view = await self.get(subject, sid)
        view = {**view, "turns": view["active_turns"]}
        from core.assistant.procurement_ops import ground_line_adds

        command = getattr(body, "procurement_line_edit", None)
        if not command and view.get("line_edit_allowed"):
            # Readback may synthesize legacy IDs. A normal turn continues from the
            # sealed snapshot, not from its presentation projection.
            view["requirement_state"] = (view["turns"] or [{}])[-1].get("requirement_state", {})
        safe = self.safe({"content": body.content, "facts": body.facts})
        fingerprint = digest(body.model_dump(mode="json", exclude_unset=False))
        interpreted = None
        investigation = None
        cached = None
        prefetched_catalog = None
        turn_scope = None
        turn_fallback = None
        classification = None
        submitted_route = None
        identity = (subject.tenant, subject.id, sid, str(body.turn_key))
        request = request if request is not None else getattr(self.adapters, "http_request", None)
        if view["business_type"] == "procurement":
            procurement_conversation.reject_client_conditions(body.facts)
            if not command and view["submissions"] and "procurement_draft" not in body.facts:
                submitted_route = submitted_procurement.followup_route(body.content)
                if (
                    submitted_route is None
                    and body.routing_key is None
                    and body.intake_key is None
                    and view["version"] == body.expected_version
                ):
                    aftercare_model = bind_thinking_mode(aftercare_model, body.thinking_mode)
                    context = aftercare_classifier.model_context(body.content)
                    async with self.approvals.connection() as rconn, rconn.transaction():
                        # Fence the short reservation against concurrent turn writes. This
                        # shared row lock is released before any provider work starts.
                        await rconn.execute(
                            "SELECT id FROM memory_sessions WHERE id=%s AND tenant=%s "
                            "AND owner_id=%s FOR KEY SHARE",
                            (sid, subject.tenant, subject.id),
                        )
                        observed = await self.row(rconn, subject, sid)
                        refs = await draft_history.submission_refs(rconn, sid)
                        if (
                            observed["version"] == body.expected_version
                            and refs == view["submissions"]
                            and not await draft_history.find_turn(rconn, sid, str(body.turn_key))
                            and await submitted_procurement.can_classify(
                                rconn,
                                self.approvals.on_connection(rconn),
                                subject,
                                refs,
                                body.content,
                            )
                        ):
                            amount, reason = await aftercare_classifier.reserve(
                                rconn,
                                identity,
                                fingerprint,
                                body.expected_version,
                                aftercare_model,
                                settings,
                                context,
                            )
                        else:
                            amount, reason = None, "classification_not_eligible"
                    classification = (
                        aftercare_classifier.Outcome(reason=reason)
                        if reason
                        else await aftercare_classifier.classify(aftercare_model, context, amount)
                    )
        has_non_hint_facts = any(k != "procurement_item_id" for k in body.facts)
        # Strictly outside any conversation advisory lock or write transaction.
        if (
            view["business_type"] == "procurement"
            and not command
            and not view["submissions"]
            and body.routing_key is None
            and (not has_non_hint_facts or body.intake_key is not None)
            and view["version"] == body.expected_version
        ):
            import httpx
            from fastapi import HTTPException

            from core.assistant.procurement_dialogue import revocation_kind
            from core.assistant.procurement_interpreter import (
                INTAKE_CACHE,
                ProcurementInterpreter,
                is_affirmative_only,
                is_short_chitchat,
            )

            text = safe["content"]
            async with self.approvals.connection() as rconn:
                already_saved = await (
                    await rconn.execute(
                        "SELECT 1 FROM assistant_turns WHERE session_id=%s AND turn_key=%s",
                        (sid, str(body.turn_key)),
                    )
                ).fetchone()
            if not already_saved:
                interpreter_model = bind_thinking_mode(interpreter_model, body.thinking_mode)
                cached = (
                    INTAKE_CACHE.get(subject.tenant, subject.id, body.intake_key, content=text)
                    if body.intake_key is not None
                    else None
                )
                if body.intake_key is not None and cached is None:
                    raise ApprovalError(409, "assistant_procurement_intake_expired")
                narrow = procurement_conversation.stock_draft_condition(text)
                if narrow and has_non_hint_facts:
                    raise ApprovalError(422, "assistant_procurement_draft_invalid")
                if narrow or (
                    cached is None
                    and (
                        not has_non_hint_facts
                        and not procurement_conversation.blocks_append_interpretation(
                            text, (view["turns"] or [{}])[-1]
                        )
                        and not is_affirmative_only(text)
                        and not is_short_chitchat(text)
                        and not revocation_kind(text)
                        and not procurement_conversation.requests_draft_quote(text)
                    )
                ):
                    if procurement_conversation.requests_investigation(text):
                        investigation = await self.investigate_procurement(
                            subject, text, view, request, interpreter_model
                        )
                    elif interpreter_model is not None and interpreter_model.readiness() is None:
                        if request is not None:
                            try:
                                prefetched_catalog = (
                                    await procurement_conversation.authorized_catalog(
                                        request, subject
                                    )
                                )
                            except (httpx.HTTPError, TimeoutError, HTTPException, ApprovalError):
                                prefetched_catalog = []
                        interpreter = ProcurementInterpreter(
                            interpreter_model, self.approvals, settings
                        )
                        with model_trace.outbound("procurement_turn") as turn_scope:
                            interpreted = await interpreter.interpret(
                                text,
                                catalog=prefetched_catalog or [],
                                scoreboard=procurement_conversation.interpreter_scoreboard(view),
                                recent_turns=procurement_conversation.recent_turns_summary(view),
                            )
                        if interpreted is None:
                            turn_fallback = interpreter._last_error_kind or "proposal_unavailable"
                    elif interpreter_model is not None:
                        turn_fallback = interpreter_model.readiness()

        def discarded(reason):
            if classification and classification.attempted:
                aftercare_classifier.trace("discarded", classification, reason=reason)
            if turn_scope:
                turn_scope.decision("discarded", schema="turn_proposal.v2", fallback_reason=reason)
            if investigation is not None:
                investigation.trace_decision(discarded=reason)

        decision_after_commit = None
        async with (
            self.approvals.session("assistant:" + sid, wait_for_lock=True) as (conn, _),
            conn.transaction(),
        ):
            try:
                row = await self.row(conn, subject, sid, lock=True)
                bound = self.on_connection(conn)
                await bound.admit(subject, row["business_type"])
            except ApprovalError:
                discarded("authorization_changed")
                raise
            prior = await draft_history.find_turn(conn, sid, str(body.turn_key))
            if prior:
                discarded("turn_replayed")
                saved = self.open(subject, sid, prior["content"])
                saved_state = saved.get("requirement_state", {})
                if saved.get("project_line_ids"):
                    saved_state = procurement_line_edit.numbered(saved_state)
                if saved.get("operation_kind"):
                    raise ApprovalError(409, "assistant_operation_key_conflict")
                if prior["input_hash"] != fingerprint:
                    raise ApprovalError(409, "assistant_turn_key_payload_mismatch")
                if row["business_type"] == "procurement":
                    tombstone = await successor_discard.latest_tombstone(conn, sid, row["version"])
                    if prior["version"] < tombstone.get("version", 0):
                        raise ApprovalError(409, successor_discard.CHANGED)
                return {
                    "turn_key": str(body.turn_key),
                    "version": prior["version"],
                    "replayed": True,
                    **(
                        {
                            "requirement_state": saved_state,
                            **(
                                {"current_revision": saved["current_revision"]}
                                if "current_revision" in saved
                                else {}
                            ),
                            **(
                                {"procurement_reply": saved["procurement_reply"]}
                                if saved.get("procurement_reply")
                                else {}
                            ),
                            **(
                                {"investigation": saved["investigation"]}
                                if "investigation" in saved
                                else {}
                            ),
                        }
                        if row["business_type"] == "procurement"
                        else {}
                    ),
                }
            if row["version"] != body.expected_version:
                discarded("version_changed")
            self.version(row, body.expected_version)
            if row["business_type"] == "procurement":
                self.version(row, view["version"])
                locked_refs = await draft_history.submission_refs(conn, sid)
                if view["submissions"] or locked_refs:
                    await aftercare_classifier.prior_claim(
                        conn, identity, fingerprint, body.expected_version
                    )
                if (
                    classification
                    and classification.attempted
                    and (
                        locked_refs != view["submissions"]
                        or not await submitted_procurement.can_classify(
                            conn, bound.approvals, subject, locked_refs, body.content
                        )
                    )
                ):
                    discarded("submission_or_visibility_changed")
                    classification = None
                    submitted_route = None
                view["submissions"] = locked_refs
                if view["submissions"]:
                    # Submission does not necessarily advance version.
                    if turn_scope or investigation is not None:
                        discarded("submission_changed")
                    cached = interpreted = investigation = prefetched_catalog = None
                    if (raw := safe["facts"].get("procurement_draft")) is not None:
                        try:
                            draft = procurement_draft.Draft.model_validate_json(raw)
                        except ValidationError as exc:
                            raise ApprovalError(422, "assistant_procurement_draft_invalid") from exc
                        if not draft.revision_of:
                            raise ApprovalError(409, draft_history.FIRST_REQUIRED)
                        tombstone = await successor_discard.latest_tombstone(
                            conn, sid, row["version"]
                        )
                        candidate = await successor_discard.active(
                            self, conn, subject, sid, row, view["submissions"], tombstone
                        )
                        if tombstone:
                            successor_discard.require_active_draft(draft, candidate)
                        if tombstone or (candidate and candidate["correction_id"]):
                            source = await successor_discard.check_source(
                                conn, bound.approvals, subject, draft.revision_of
                            )
                            correction = None
                            if (
                                candidate
                                and candidate["source_request_id"] == draft.revision_of
                                and candidate["payment_proof"] == draft.payment_proof
                                and candidate["correction_id"]
                            ):
                                correction = await successor_discard.correction_row(
                                    conn, subject, source, candidate["correction_id"]
                                )
                                safe["correction_id"] = correction["id"]
                            await successor_discard.formal_successor(
                                conn, bound.approvals, subject, source, correction
                            )
            if command and (row["business_type"] != "procurement" or view["submissions"]):
                raise ApprovalError(409, "assistant_procurement_line_edit_unavailable")
            version = row["version"] + 1
            if body.routing_key is not None:
                from core.assistant.routing import selected_clause

                if version != 1 or body.facts:
                    raise ApprovalError(409, "assistant_routing_choice_requires_first_turn")
                clause = await selected_clause(
                    conn, subject, body.routing_key, body.content, row["business_type"]
                )
                safe["selected_content"] = self.safe(clause)
            safe["provenance"] = {
                key: {"kind": "user_turn", "turn_key": str(body.turn_key), "version": version}
                for key in body.facts
            }
            from core.assistant.personnel_goal import goal_kind

            goals = goal_kind(safe.get("selected_content", body.content))
            personnel_goals = goals & {"offboarding", "role_change", "temporary_access"}
            expected_business = {
                "role_change" if v == "temporary_access" else v for v in personnel_goals
            }
            conflict = len(personnel_goals) > 1 or (
                expected_business and expected_business != {row["business_type"]}
            )
            if row["business_type"] in {"offboarding", "role_change"} and goals & {
                "onboarding",
                "procurement",
            }:
                conflict = True
            if conflict:
                safe["business_clarification"] = dict(
                    reason="assistant_business_change_requires_new_conversation",
                    requested=sorted(goals),
                    action="create_new_business_conversation",
                )
            followup = None
            read_only = False
            if (
                row["business_type"] == "procurement"
                and view["submissions"]
                and "procurement_draft" not in safe["facts"]
            ):
                followup = await submitted_procurement.followup(
                    conn,
                    self.approvals.on_connection(conn),
                    subject,
                    view["submissions"],
                    body.content,
                    classification=classification.intent if classification else None,
                    classification_reason=classification.reason if classification else None,
                )
                branch = (followup.get("seat_aftercare") or {}).get("intent")
                if (
                    classification
                    and classification.attempted
                    and branch
                    and submitted_route is None
                ):
                    decision_after_commit = partial(
                        aftercare_classifier.trace, "model", classification, branch=branch
                    )
                elif classification:
                    decision_after_commit = partial(
                        aftercare_classifier.trace,
                        "fallback",
                        classification,
                        branch=submitted_route or "read_only_prompt",
                        reason=classification.reason,
                    )
                elif submitted_route is not None:
                    decision_after_commit = partial(
                        aftercare_classifier.trace, "rules", branch=submitted_route
                    )
            if command:
                state, reply = await procurement_line_edit.apply(
                    bound,
                    conn,
                    subject,
                    sid,
                    row,
                    view.get("requirement_state", {}),
                    command,
                    request,
                )
                safe["requirement_state"] = state
                safe["procurement_reply"] = reply
            elif followup:
                if draft := followup.get("revision_draft"):
                    draft["purpose"] = self.safe(draft["purpose"])
                safe.update(followup)
                safe["requirement_state"] = view.get("requirement_state", {})
                read_only = bool(followup.get("procurement_reply"))
            elif row["business_type"] == "procurement":
                if cached is not None and not has_non_hint_facts:
                    last = (view["turns"] or [{}])[-1]
                    if (version == 1 and cached.parent_key is not None) or (
                        version > 1
                        and (
                            cached.parent_key is None
                            or cached.parent_key != last.get("intake_key")
                            or cached.chain_id != last.get("intake_chain")
                        )
                    ):
                        raise ApprovalError(409, "assistant_procurement_intake_chain_mismatch")
                    safe["intake_key"] = str(body.intake_key)
                    safe["intake_chain"] = cached.chain_id
                state, reply, read_only = await procurement_conversation.process(
                    self,
                    subject,
                    view,
                    safe,
                    conn,
                    interpreted=ground_line_adds(
                        interpreted,
                        safe["content"],
                        procurement_conversation.proposal_base(view.get("requirement_state") or {}),
                        prefetched_catalog or [],
                    ),
                    catalog=prefetched_catalog,
                    cached_intake=cached if not has_non_hint_facts else None,
                    investigation=investigation,
                )
                if not read_only:
                    state, reply = procurement_conversation.carry_investigation_conditions(
                        view.get("requirement_state") or {},
                        state,
                        reply,
                        text=safe.get("selected_content", safe["content"]),
                        preconditions=investigation.preconditions if investigation else None,
                    )
                safe["requirement_state"] = state
                if reply:
                    safe["procurement_reply"] = self.safe(reply)
                if investigation is not None:
                    decision_after_commit = partial(
                        investigation.trace_decision,
                        discarded="business_guard" if safe.get("business_clarification") else None,
                    )
                elif interpreted is not None and safe.get("business_clarification"):
                    decision_after_commit = partial(discarded, "business_guard")
                else:
                    decision_after_commit = partial(
                        model_trace.decision,
                        "model"
                        if interpreted is not None
                        else "fallback"
                        if turn_fallback
                        else "rules",
                        touchpoint="procurement_turn",
                        scope=turn_scope,
                        schema="turn_proposal.v2",
                        protocol="validated" if interpreted is not None else None,
                        selected_branch=(
                            "proposal"
                            if interpreted is not None
                            else "cached_intake"
                            if cached
                            else "deterministic"
                        ),
                        fallback_reason=turn_fallback,
                    )
            reply_state = None
            if row["business_type"] == "procurement":
                branch = await draft_history.active_branch(conn, sid, row["version"])
                state = draft_history.carry_branch(
                    safe["requirement_state"], view.get("requirement_state", {}), branch
                )
                if procurement_line_edit.allowed(
                    state,
                    branch=branch.version,
                    batch=await draft_history.is_batch(conn, sid),
                    submitted=bool(view["submissions"]),
                ):
                    reply_state = procurement_line_edit.numbered(state)
                    if len(state.get("lines") or []) > 1:
                        state = reply_state
                    elif reply_state != state:
                        # Replay the public receipt without assigning synthetic IDs to old drafts.
                        safe["project_line_ids"] = True
                else:
                    reply_state = state
                safe["requirement_state"] = state
            if read_only:
                safe["procurement_read_only"] = True
                if row["current_revision"] is not None:
                    safe["current_revision"] = row["current_revision"]
            await conn.execute(
                "INSERT INTO "
                "assistant_turns(session_id,turn_key,input_hash,version,content) "
                "VALUES(%s,%s,%s,%s,%s)",
                (sid, str(body.turn_key), fingerprint, version, self.seal(subject, sid, safe)),
            )
            await conn.execute(
                "UPDATE memory_sessions SET version=%s,current_revision=%s WHERE id=%s",
                (version, row["current_revision"] if read_only else None, sid),
            )
            await self.event(
                conn, sid, "turn_saved", {"version": version, "turn_key": str(body.turn_key)}
            )
            response = {
                "turn_key": str(body.turn_key),
                "version": version,
                "replayed": False,
                "business_clarification": safe.get("business_clarification"),
                **(
                    {"current_revision": safe["current_revision"]}
                    if "current_revision" in safe
                    else {}
                ),
                **(
                    {"procurement_reply": safe["procurement_reply"]}
                    if safe.get("procurement_reply")
                    else {}
                ),
                **({"requirement_state": reply_state} if reply_state is not None else {}),
                **({"investigation": safe["investigation"]} if "investigation" in safe else {}),
            }
        if decision_after_commit:
            decision_after_commit()
        return response

    @staticmethod
    def version_state(row):
        return {
            "current_version": row["version"],
            "current_revision": row["current_revision"],
        }

    @staticmethod
    def attach_version_state(exc, row):
        exc.assistant_version_state = Conversations.version_state(row)
        return exc

    async def current_state(self, subject, sid, *, fallback=None):
        """Return authorized version state for 409/503 recovery, or None if unauthorized."""
        try:
            async with self.approvals.connection() as conn:
                row = await self.row(conn, subject, sid)
                await self.admit(subject, row["business_type"])
                return self.version_state(row)
        except ApprovalError:
            return None
        except (psycopg.Error, TimeoutError, OSError):
            return fallback

    @staticmethod
    def version(row, expected):
        if row["version"] != expected:
            raise Conversations.attach_version_state(
                ApprovalError(409, "assistant_version_conflict_reload_required"),
                row,
            )

    async def proposal_row(self, conn, sid, revision):
        row = await (
            await conn.execute(
                "SELECT * FROM assistant_proposals WHERE session_id=%s AND revision=%s",
                (sid, revision),
            )
        ).fetchone()
        if not row:
            raise ApprovalError(404, "assistant_proposal_not_found")
        return row

    async def propose(self, subject, sid, body):
        view = await self.get(subject, sid)
        fingerprint = digest(body.model_dump(mode="json"))
        self.safe(body.request)
        async with self.approvals.connection() as conn:
            prior = await (
                await conn.execute(
                    "SELECT revision,input_hash FROM assistant_proposals WHERE "
                    "session_id=%s AND proposal_key=%s",
                    (sid, str(body.proposal_key)),
                )
            ).fetchone()
        if prior:
            if prior["input_hash"] != fingerprint:
                raise ApprovalError(409, "assistant_proposal_key_payload_mismatch")
            return await self.proposal(subject, sid, prior["revision"])
        self.version(view, body.expected_version)
        request = dict(body.request)
        preconditions = []
        if view["business_type"] == "procurement":
            if view["successor_discarded_since_version"] and not view["active_successor"]:
                raise ApprovalError(409, successor_discard.CHANGED)
            preconditions = procurement_conversation.proposal_preconditions(
                view.get("requirement_state", {})
            )
            await procurement_draft.require_matching(
                self.approvals,
                subject,
                sid,
                view.get("requirement_state", {}),
                request,
                body.correction_id,
            )
        if view["business_type"] == "onboarding" and view["submissions"] and not body.correction_id:
            raise ApprovalError(409, "assistant_submitted_onboarding_requires_correction")
        if (
            view["business_type"] == "procurement"
            and view["submissions"]
            and not request.get("revision_of")
            and not body.correction_id
        ):
            raise ApprovalError(409, "assistant_submitted_procurement_requires_successor")
        if "text" in request:
            request["text"] = self.safe(request["text"])
        try:
            artifact = await self.adapters.prepare(
                view["business_type"], request, body.correction_id, initial=True
            )
        except ApprovalError as exc:
            if exc.status in (409, 503):
                self.attach_version_state(exc, view)
            raise
        if view["business_type"] == "procurement":
            procurement_draft.require_budget(
                view.get("requirement_state", {}), artifact["binding"]["total_cents"]
            )
        # No client-supplied observation, readiness, executable DAG or model action is trusted.
        payload = {
            "request": artifact["body"].model_dump(mode="json"),
            "correction_id": body.correction_id,
            "preview": artifact["preview"],
            "source_version": body.expected_version,
            "observations": self.public_request(artifact["binding"]),
            "observed_at": datetime.now(UTC).isoformat(),
        }
        binding = self.observation_digest(artifact["binding"], preconditions)
        async with (
            self.approvals.session("assistant:" + sid, wait_for_lock=True) as (conn, _),
            conn.transaction(),
        ):
            row = await self.row(conn, subject, sid, lock=True)
            prior = await (
                await conn.execute(
                    "SELECT revision,input_hash FROM assistant_proposals WHERE "
                    "session_id=%s AND proposal_key=%s",
                    (sid, str(body.proposal_key)),
                )
            ).fetchone()
            if prior:
                if prior["input_hash"] != fingerprint:
                    raise ApprovalError(409, "assistant_proposal_key_payload_mismatch")
                revision = prior["revision"]
            else:
                self.version(row, body.expected_version)
                bound = self.approvals.on_connection(conn)
                if view["business_type"] == "procurement":
                    if (
                        not request.get("revision_of")
                        and not body.correction_id
                        and await draft_history.has_submission(conn, sid)
                    ):
                        raise ApprovalError(
                            409, "assistant_submitted_procurement_requires_successor"
                        )
                    tombstone = await successor_discard.latest_tombstone(conn, sid, row["version"])
                    if request.get("revision_of") or body.correction_id:
                        refs = await draft_history.submission_refs(conn, sid)
                        candidate = await successor_discard.active(
                            self, conn, subject, sid, row, refs, tombstone
                        )
                        if tombstone:
                            successor_discard.require_active_proposal(
                                candidate, payload["request"], body.correction_id
                            )
                        if (
                            candidate
                            and payload["request"].get("revision_of")
                            == candidate["source_request_id"]
                        ):
                            payload["successor_draft_turn_key"] = candidate["draft_turn_key"]
                    await procurement_draft.require_matching(
                        bound,
                        subject,
                        sid,
                        view.get("requirement_state", {}),
                        request,
                        body.correction_id,
                    )
                await self.adapters.revalidate(
                    bound, view["business_type"], artifact, body.correction_id
                )
                if preconditions:
                    await procurement_conversation.recheck_preconditions(
                        bound, subject, preconditions, artifact["binding"]
                    )
                    payload["preconditions"] = preconditions
                proposal_digest = digest(
                    {"business": view["business_type"], "payload": payload, "binding": binding}
                )
                latest = await (
                    await conn.execute(
                        "SELECT COALESCE(MAX(revision),0)+1 AS revision FROM "
                        "assistant_proposals WHERE session_id=%s",
                        (sid,),
                    )
                ).fetchone()
                revision = latest["revision"]
                await conn.execute(
                    "INSERT INTO "
                    "assistant_proposals(session_id,revision,proposal_key,input_hash,"
                    "digest,payload,binding,expires_at,source_version) "
                    "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        sid,
                        revision,
                        str(body.proposal_key),
                        fingerprint,
                        proposal_digest,
                        self.seal(subject, sid, payload),
                        binding,
                        min(row["expires_at"], artifact["expires"]),
                        body.expected_version,
                    ),
                )
                await conn.execute(
                    "UPDATE memory_sessions SET version=version+1,current_revision=%s WHERE id=%s",
                    (revision, sid),
                )
                await self.event(
                    conn,
                    sid,
                    "proposal_created",
                    {"revision": revision, "proposal_digest": proposal_digest},
                )
                if view["business_type"] == "procurement":
                    await self.event(
                        conn,
                        sid,
                        "procurement_previewed",
                        {
                            "revision": revision,
                            "kind": artifact["preview"]["kind"],
                            "ready_for_approval": artifact["preview"]["full_plan_preview_ready"],
                        },
                    )
                if view["business_type"] == "onboarding":
                    await self.event(
                        conn,
                        sid,
                        "onboarding_previewed",
                        {"revision": revision, "kind": artifact["preview"]["kind"]},
                    )
        return await self.proposal(subject, sid, revision)

    async def proposal(self, subject, sid, revision):
        view = await self.get(subject, sid)
        async with self.approvals.connection() as conn:
            row = await self.proposal_row(conn, sid, revision)
            payload = self.open(subject, sid, row["payload"])
            confirmed = await (
                await conn.execute(
                    "SELECT id,expires_at FROM assistant_confirmations WHERE session_id=%s "
                    "AND revision=%s",
                    (sid, revision),
                )
            ).fetchone()
            previous = await (
                await conn.execute(
                    "SELECT revision,payload,binding FROM assistant_proposals "
                    "WHERE session_id=%s AND revision<%s ORDER BY revision DESC LIMIT 1",
                    (sid, revision),
                )
            ).fetchone()
        # Never expose original signed tokens or executable plan arguments.
        request = self.public_request(payload["request"])
        previous_payload = self.open(subject, sid, previous["payload"]) if previous else {}
        changed = [
            key
            for key in sorted(set(payload["request"]) | set(previous_payload.get("request", {})))
            if payload["request"].get(key) != previous_payload.get("request", {}).get(key)
        ]
        changed = [
            key for key in changed if key not in {"auto_confirmation", "confirmed_plan_digest"}
        ]
        if previous and previous["binding"] != row["binding"]:
            changed.append("trusted_observation")
        return {
            "revision": revision,
            "proposal_digest": row["digest"],
            "version": view["version"],
            "current": view["current_revision"] == revision,
            "expires_at": row["expires_at"].isoformat(),
            "available": view["current_revision"] == revision
            and row["expires_at"] > datetime.now(UTC),
            "request": self.safe(request),
            "preview": payload["preview"],
            "source_version": payload["source_version"],
            "observation_digest": row["binding"],
            "observation_source": {
                "kind": "authorized_business_adapter",
                "business_type": view["business_type"],
                "observed_at": payload["observed_at"],
                "expires_at": row["expires_at"].isoformat(),
            },
            "confirmation_id": str(confirmed["id"]) if confirmed else None,
            "previous_revision": previous["revision"] if previous else None,
            "changed_fields": changed,
        }

    async def prepare_saved(self, subject, sid, revision):
        view = await self.get(subject, sid)
        async with self.approvals.connection() as conn:
            proposal = await self.proposal_row(conn, sid, revision)
        if view["current_revision"] != revision or proposal["expires_at"] <= datetime.now(UTC):
            raise ApprovalError(409, "assistant_proposal_stale_or_expired")
        payload = self.open(subject, sid, proposal["payload"])
        if view["business_type"] == "procurement":
            await procurement_draft.require_matching(
                self.approvals,
                subject,
                sid,
                view.get("requirement_state", {}),
                payload["request"],
                payload["correction_id"],
            )
        try:
            artifact = await self.adapters.prepare(
                view["business_type"], payload["request"], payload["correction_id"]
            )
        except ApprovalError as exc:
            if exc.status in (409, 503):
                self.attach_version_state(exc, view)
            raise
        # Investigation-bound revisions check both their original baseline and the
        # formal binding inside the same transaction that may consume them.
        if not payload.get("preconditions") and digest(artifact["binding"]) != proposal["binding"]:
            raise ApprovalError(409, "assistant_observation_changed_new_proposal_required")
        if view["business_type"] == "procurement":
            procurement_draft.require_budget(
                view.get("requirement_state", {}), artifact["binding"]["total_cents"]
            )
        return view, proposal, payload, artifact

    @staticmethod
    def observation_digest(binding, preconditions):
        conditioned_items = {
            condition["item_id"]
            for condition in preconditions
            if condition["kind"] == "min_available"
        }
        if conditioned_items:
            # The floor is rechecked live; the allocation and every other binding field still match.
            binding = {
                **binding,
                "reused_licenses": [
                    {k: v for k, v in license.items() if k != "available"}
                    if license["item_id"] in conditioned_items
                    else license
                    for license in binding["reused_licenses"]
                ],
            }
        return digest(binding)

    @staticmethod
    async def recheck_saved_conditions(bound, subject, proposal, payload, artifact):
        if conditions := payload.get("preconditions"):
            await procurement_conversation.recheck_preconditions(
                bound, subject, conditions, artifact["binding"]
            )
            if (
                Conversations.observation_digest(artifact["binding"], conditions)
                != proposal["binding"]
            ):
                raise ApprovalError(409, "assistant_observation_changed_new_proposal_required")

    async def confirm(self, subject, sid, body):
        view, proposal, payload, artifact = await self.prepare_saved(subject, sid, body.revision)
        if body.proposal_digest != proposal["digest"]:
            raise ApprovalError(409, "assistant_proposal_digest_mismatch")
        async with (
            self.approvals.session("assistant:" + sid, wait_for_lock=True) as (conn, _),
            conn.transaction(),
        ):
            row = await self.row(conn, subject, sid, lock=True)
            if row["current_revision"] != body.revision:
                raise ApprovalError(409, "assistant_proposal_stale_or_expired")
            bound = self.approvals.on_connection(conn)
            if view["business_type"] == "procurement":
                await self.recheck_saved_conditions(bound, subject, proposal, payload, artifact)
                await procurement_draft.require_matching(
                    bound,
                    subject,
                    sid,
                    view.get("requirement_state", {}),
                    payload["request"],
                    payload["correction_id"],
                )
            await self.adapters.revalidate(
                bound,
                view["business_type"],
                artifact,
                payload["correction_id"],
            )
            prior = await (
                await conn.execute(
                    "SELECT * FROM assistant_confirmations WHERE session_id=%s AND "
                    "(revision=%s OR confirmation_key=%s)",
                    (sid, body.revision, str(body.confirmation_key)),
                )
            ).fetchall()
            if any(p["revision"] != body.revision for p in prior):
                raise ApprovalError(409, "assistant_confirmation_key_conflict")
            if prior:
                saved = prior[0]
                if (
                    saved["expires_at"] <= datetime.now(UTC)
                    or saved["digest"] != proposal["digest"]
                ):
                    raise ApprovalError(409, "assistant_confirmation_stale_or_expired")
                if saved["subject_digest"] != digest(subject.model_dump(mode="json")):
                    raise ApprovalError(409, "assistant_confirmation_scope_changed")
                return {
                    "confirmation_id": str(saved["id"]),
                    "expires_at": saved["expires_at"].isoformat(),
                    "revision": body.revision,
                }
            self.version(row, body.expected_version)
            cid = str(uuid5(NAMESPACE_URL, sid + ":" + str(body.revision)))
            expiry = min(proposal["expires_at"], artifact["expires"], row["expires_at"])
            if expiry <= datetime.now(UTC):
                raise ApprovalError(409, "assistant_proposal_stale_or_expired")
            await conn.execute(
                "INSERT INTO "
                "assistant_confirmations(id,session_id,revision,confirmation_key,digest,"
                "subject_digest,expires_at) VALUES(%s,%s,%s,%s,%s,%s,%s)",
                (
                    cid,
                    sid,
                    body.revision,
                    str(body.confirmation_key),
                    proposal["digest"],
                    digest(subject.model_dump(mode="json")),
                    expiry,
                ),
            )
            await self.event(
                conn, sid, "proposal_confirmed", {"revision": body.revision, "confirmation_id": cid}
            )
            return {
                "confirmation_id": cid,
                "expires_at": expiry.isoformat(),
                "revision": body.revision,
            }

    async def recover(self, subject, sid, key, *, allow_missing=False):
        async with self.approvals.connection() as conn:
            row = await self.row(conn, subject, sid, allow_deleted=True)
            await self.admit(subject, row["business_type"])
            proof = await (
                await conn.execute(
                    "SELECT * FROM assistant_submissions WHERE session_id=%s AND business_key=%s",
                    (sid, key),
                )
            ).fetchone()
        if not proof:
            if allow_missing:
                return None
            raise ApprovalError(404, "assistant_submission_not_committed")
        if proof["request_kind"] == "approval":
            result = await self.approvals.get(proof["request_id"], subject)
        else:
            from core.access_lifecycle.personnel import get

            result = await get(self.approvals, subject, proof["request_id"])
        return {
            "confirmation_id": str(proof["confirmation_id"]),
            "request_ref": {"kind": proof["request_kind"], "id": proof["request_id"]},
            "status": result["status"],
            "proposal_digest": proof["proposal_digest"],
        }

    async def submit(self, subject, sid, confirmation_id, key):
        prior = await self.recover(subject, sid, key, allow_missing=True)
        if prior:
            if prior["confirmation_id"] != confirmation_id:
                raise ApprovalError(409, "assistant_submission_key_conflict")
            return prior
        async with self.approvals.connection() as conn:
            confirmation = await (
                await conn.execute(
                    "SELECT * FROM assistant_confirmations WHERE session_id=%s AND id=%s",
                    (sid, confirmation_id),
                )
            ).fetchone()
        if not confirmation:
            raise ApprovalError(404, "assistant_confirmation_not_found")
        view, proposal, payload, artifact = await self.prepare_saved(
            subject, sid, confirmation["revision"]
        )
        async with (
            self.approvals.session("assistant:" + sid, wait_for_lock=True) as (conn, _),
            conn.transaction(),
        ):
            row = await self.row(conn, subject, sid, lock=True)
            used = await (
                await conn.execute(
                    "SELECT * FROM assistant_submissions WHERE session_id=%s AND "
                    "(confirmation_id=%s OR business_key=%s)",
                    (sid, confirmation_id, key),
                )
            ).fetchall()
            if used:
                if any(
                    str(p["confirmation_id"]) != confirmation_id or str(p["business_key"]) != key
                    for p in used
                ):
                    raise ApprovalError(409, "assistant_confirmation_already_consumed")
            else:
                confirmation = await (
                    await conn.execute(
                        "SELECT * FROM assistant_confirmations WHERE session_id=%s AND "
                        "id=%s FOR UPDATE",
                        (sid, confirmation_id),
                    )
                ).fetchone()
                if not confirmation or confirmation["digest"] != proposal["digest"]:
                    raise ApprovalError(409, "assistant_confirmation_digest_mismatch")
                if (
                    row["current_revision"] != confirmation["revision"]
                    or confirmation["expires_at"] <= datetime.now(UTC)
                    or proposal["expires_at"] <= datetime.now(UTC)
                ):
                    raise ApprovalError(409, "assistant_confirmation_stale_or_expired")
                if confirmation["subject_digest"] != digest(subject.model_dump(mode="json")):
                    raise ApprovalError(409, "assistant_confirmation_scope_changed")
                bound = self.approvals.on_connection(conn)
                await ensure_active_member(conn, subject)
                if view["business_type"] == "procurement":
                    await self.recheck_saved_conditions(bound, subject, proposal, payload, artifact)
                    await procurement_draft.require_matching(
                        bound,
                        subject,
                        sid,
                        view.get("requirement_state", {}),
                        payload["request"],
                        payload["correction_id"],
                    )
                original_key = str(
                    uuid5(NAMESPACE_URL, json.dumps(["assistant-submission-v2", sid, key]))
                )
                ref = await self.adapters.submit(
                    bound, view["business_type"], artifact, original_key, payload["correction_id"]
                )
                await conn.execute(
                    "INSERT INTO "
                    "assistant_submissions(session_id,business_key,confirmation_id,"
                    "proposal_digest,request_kind,request_id) VALUES(%s,%s,%s,%s,%s,%s)",
                    (sid, key, confirmation_id, proposal["digest"], ref["kind"], ref["id"]),
                )
                await self.event(
                    conn,
                    sid,
                    "submitted",
                    {"revision": confirmation["revision"], "request_ref": ref},
                )
                await self.approvals.audit.append(
                    conn,
                    subject.tenant,
                    "user:" + subject.id,
                    "assistant.submitted",
                    {
                        "session_id": sid,
                        "confirmation_id": confirmation_id,
                        "proposal_digest": proposal["digest"],
                        "request_ref": ref,
                    },
                )
        return await self.recover(subject, sid, key)

    async def events(self, subject, sid, after=0, limit=100):
        await self.get(subject, sid)
        async with self.approvals.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT cursor,kind,data,created_at FROM assistant_events WHERE "
                    "session_id=%s AND cursor>%s ORDER BY cursor LIMIT %s",
                    (sid, after, limit + 1),
                )
            ).fetchall()
        return {
            "items": rows[:limit],
            "next_cursor": rows[min(len(rows), limit) - 1]["cursor"] if rows else after,
            "has_more": len(rows) > limit,
        }

    async def forget(self, subject, sid):
        async with (
            self.approvals.session("assistant:" + sid, wait_for_lock=True) as (conn, _),
            conn.transaction(),
        ):
            await self.row(conn, subject, sid, lock=True, allow_deleted=True)
            await ensure_active_member(conn, subject)
            await self.erase(conn, sid)
        return {"status": "forgotten", "business_records_retained": True}
