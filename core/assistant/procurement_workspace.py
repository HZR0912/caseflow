"""Owned projection and versioned editing of the shared procurement requirement."""

from contextlib import asynccontextmanager
from typing import Literal
from uuid import NAMESPACE_URL, uuid4, uuid5

from pydantic import Field

from core.assistant.procurement_draft import Draft, DraftLine, aligns
from core.errors import ApprovalError
from core.graph.approval_service import digest
from core.graph.contracts import StrictModel


class Demand(StrictModel):
    lines: list[DraftLine] = Field(min_length=1, max_length=1)
    purpose: str = Field(max_length=500)
    budget_cents: int | None = Field(strict=True, ge=0)
    assignment_intent: Literal["assign_now", "buy_then_assign"]

    def view(self):
        return {
            **self.model_dump(mode="json", exclude_defaults=True),
            "budget_cents": self.budget_cents,
        }


class Save(StrictModel):
    expected_version: int = Field(strict=True, ge=0)
    draft: Demand


class Submit(Save):
    expected_total_cents: int = Field(strict=True, ge=0)
    quote: str = Field(min_length=1, max_length=8192)
    exception_reason: str | None = Field(default=None, min_length=1, max_length=500)

    def fingerprint(self):
        return digest(
            {"kind": "procurement_workspace_submit", "body": self.model_dump(mode="json")}
        )


class WorkspaceDraft:
    def __init__(self, conversations, subject, sid):
        self.conversations, self.subject, self.sid = conversations, subject, sid

    @asynccontextmanager
    async def state(self, *, write=False):
        service, subject, sid = self.conversations, self.subject, self.sid
        await service.admit(subject, "procurement")
        session = (
            service.approvals.session("assistant:" + sid, wait_for_lock=True)
            if write
            else service.approvals.connection()
        )
        async with session as resource:
            conn = resource[0] if write else resource
            async with conn.transaction():
                row = await service.row(conn, subject, sid, lock=True)
                if row["business_type"] != "procurement":
                    raise ApprovalError(404, "assistant_procurement_workspace_not_found")
                latest = await (
                    await conn.execute(
                        "SELECT content FROM assistant_turns WHERE session_id=%s "
                        "ORDER BY version DESC LIMIT 1",
                        (sid,),
                    )
                ).fetchone()
                state = (
                    service.open(subject, sid, latest["content"]).get("requirement_state", {})
                    if latest
                    else {}
                )
                ref = await (
                    await conn.execute(
                        "SELECT request_id,request_kind,business_key,proposal_digest FROM "
                        "assistant_submissions WHERE session_id=%s ORDER BY created_at LIMIT 1",
                        (sid,),
                    )
                ).fetchone()
                yield conn, row, state, ref

    @staticmethod
    def demand(state):
        if any(state.get(key) for key in ("quantity_pending", "budget_pending", "ask")):
            return None
        raw = state.get("draft")
        if raw:
            draft = Draft.model_validate(raw)
            if draft.revision_of or len(draft.lines) != 1 or not aligns(state, draft):
                return None
            if state.get("purpose") and state["purpose"] != draft.purpose:
                return None
        elif state.get("item_id") and state.get("quantity"):
            draft = Draft(
                lines=[
                    DraftLine(
                        item_id=state["item_id"],
                        quantity=state["quantity"],
                        assignee_ids=state.get("assignee_ids", []),
                    )
                ],
                purpose=state.get("purpose", ""),
            )
        else:
            return None
        return Demand(
            lines=draft.lines,
            purpose=draft.purpose,
            budget_cents=state.get("budget_cents"),
            assignment_intent="buy_then_assign"
            if state.get("deferred_assignment")
            else "assign_now",
        )

    def view(self, row, state, ref):
        demand = self.demand(state) if not ref else None
        return {
            "version": row["version"],
            "draft": demand.view() if demand else None,
            "request_ref": {"kind": ref["request_kind"], "id": ref["request_id"]} if ref else None,
            "changed_fields": state.get("workspace_changed_fields", []),
        }

    async def get(self):
        async with self.state() as (_, row, state, ref):
            return self.view(row, state, ref)

    def validate_edit(self, row, state, ref, body):
        self.conversations.version(row, body.expected_version)
        original = self.demand(state)
        if ref or not original or original.assignment_intent != "buy_then_assign":
            raise ApprovalError(409, "assistant_procurement_workspace_not_editable")
        if (body.draft.assignment_intent, body.draft.budget_cents) != (
            original.assignment_intent,
            original.budget_cents,
        ):
            raise ApprovalError(409, "assistant_procurement_workspace_constraints_changed")
        line = body.draft.lines[0]
        if line.reuse != original.lines[0].reuse:
            raise ApprovalError(409, "assistant_procurement_workspace_constraints_changed")
        if (
            len(set(line.assignee_ids)) != len(line.assignee_ids)
            or len(line.assignee_ids) > line.quantity
        ):
            raise ApprovalError(422, "assistant_procurement_draft_invalid")
        return original

    @staticmethod
    def validate_purchase(state, draft):
        line = draft.lines[0]
        if state.get("reuse") or line.reuse:
            raise ApprovalError(409, "assistant_procurement_workspace_reuse_not_supported")
        if not draft.purpose.strip():
            raise ApprovalError(422, "assistant_procurement_purpose_pending")
        if line.quantity == 1 and not line.assignee_ids:
            # The original P7 contract assigns a single seat with no recipient to self.
            raise ApprovalError(409, "assistant_procurement_single_unassigned_unsupported")

    async def save(self, body, check):
        async with self.state(write=True) as (conn, row, state, ref):
            original = self.validate_edit(row, state, ref, body)
            await check(body.draft, self.conversations.approvals.on_connection(conn))
            if body.draft == original:
                return self.view(row, state, ref)
            row, state = await self.persist(conn, row, state, body.draft, original)
            return self.view(row, state, None)

    async def quote(self, body, fetch):
        async with self.state(write=True) as (conn, row, state, ref):
            self.validate_edit(row, state, ref, body)
            self.validate_purchase(state, body.draft)
            return await fetch(body.draft, self.conversations.approvals.on_connection(conn))

    @staticmethod
    def require_matching_submit(ref, body, key):
        if str(ref["business_key"]) != key or ref["proposal_digest"] != body.fingerprint():
            raise ApprovalError(409, "assistant_procurement_workspace_submit_key_conflict")

    async def lookup(self, body, key):
        async with self.state() as (_, row, state, ref):
            if not ref:
                self.validate_edit(row, state, ref, body)
                raise ApprovalError(404, "assistant_procurement_workspace_submit_not_committed")
            self.require_matching_submit(ref, body, key)
            return self.view(row, state, ref)

    async def submit(self, body, key, create):
        service, subject, sid = self.conversations, self.subject, self.sid
        proof = body.fingerprint()
        action_id = str(uuid5(NAMESPACE_URL, f"assistant-procurement-workspace:{sid}:{key}"))
        async with self.state(write=True) as (conn, row, state, ref):
            if ref and str(ref["business_key"]) == key:
                self.require_matching_submit(ref, body, key)
                return self.view(row, state, ref)
            original = self.validate_edit(row, state, ref, body)
            self.validate_purchase(state, body.draft)
            service.safe({"purpose": body.draft.purpose, "exception_reason": body.exception_reason})
            if (
                body.draft.budget_cents is not None
                and body.expected_total_cents > body.draft.budget_cents
            ):
                raise ApprovalError(409, "assistant_procurement_over_budget")
            result = await create(service.approvals.on_connection(conn), action_id)
            if not result.get("id"):
                raise ApprovalError(409, "assistant_original_submission_blocked")
            if body.draft != original:
                row, state = await self.persist(conn, row, state, body.draft, original)
            else:
                await conn.execute(
                    "UPDATE memory_sessions SET version=version+1,current_revision=NULL "
                    "WHERE id=%s",
                    (sid,),
                )
                row = {**row, "version": row["version"] + 1, "current_revision": None}
            # Reuse the original conversation-to-request index. The workspace click
            # has its own action ID and digest; it is not a consumable D2 confirmation.
            await conn.execute(
                "INSERT INTO assistant_submissions(session_id,business_key,confirmation_id,"
                "proposal_digest,request_kind,request_id) VALUES(%s,%s,%s,%s,'approval',%s)",
                (sid, key, action_id, proof, result["id"]),
            )
            request_ref = {"kind": "approval", "id": result["id"]}
            await service.event(
                conn, sid, "submitted", {"request_ref": request_ref, "source": "workspace"}
            )
            await service.approvals.audit.append(
                conn,
                subject.tenant,
                "user:" + subject.id,
                "assistant.submitted",
                {"session_id": sid, "workspace_action_id": action_id, "request_ref": request_ref},
            )
            return {
                "version": row["version"],
                "draft": None,
                "request_ref": request_ref,
                "changed_fields": state.get("workspace_changed_fields", []),
            }

    async def persist(self, conn, row, state, draft, original):
        service, subject, sid = self.conversations, self.subject, self.sid
        line = draft.lines[0]
        state = {
            **state,
            "item_id": line.item_id,
            "quantity": line.quantity,
            "purpose": draft.purpose,
            "draft": Draft(lines=draft.lines, purpose=draft.purpose).model_dump(mode="json"),
        }
        changed = [
            key for key in ("lines", "purpose") if getattr(draft, key) != getattr(original, key)
        ]
        state["workspace_changed_fields"] = changed
        payload = service.safe(
            {
                "content": "在采购工作台保存需求",
                "facts": {},
                "requirement_state": state,
            }
        )
        version = row["version"] + 1
        await conn.execute(
            "INSERT INTO assistant_turns(session_id,turn_key,input_hash,version,content) "
            "VALUES(%s,%s,%s,%s,%s)",
            (sid, str(uuid4()), digest(payload), version, service.seal(subject, sid, payload)),
        )
        await conn.execute(
            "UPDATE memory_sessions SET version=%s,current_revision=NULL WHERE id=%s",
            (version, sid),
        )
        await service.event(
            conn,
            sid,
            "procurement_workspace_saved",
            {"version": version, "changed_fields": changed},
        )
        return {**row, "version": version, "current_revision": None}, state
