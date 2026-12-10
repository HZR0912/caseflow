"""Owned projection and versioned editing of the shared procurement requirement."""

from contextlib import asynccontextmanager
from typing import Literal
from uuid import NAMESPACE_URL, uuid4, uuid5

from pydantic import Field, model_validator

from core.assistant.procurement_conversation import proposal_preconditions, recheck_preconditions
from core.assistant.procurement_draft import (
    Draft,
    DraftLine,
    aligns,
    allocate,
    structured_draft,
    sync_saved_lines,
    validate_lines,
)
from core.assistant.procurement_goal import require_resolved
from core.assistant.procurement_readiness import readiness
from core.assistant.restore_rules import reuse_mode
from core.errors import ApprovalError
from core.graph.approval_service import digest
from core.graph.contracts import StrictModel


class Demand(StrictModel):
    lines: list[DraftLine] = Field(min_length=1, max_length=5)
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
    quote: str | None = Field(
        default=None, min_length=1, max_length=8192, exclude_if=lambda v: v is None
    )
    quotes: list[str | None] | None = Field(
        default=None, min_length=1, max_length=5, exclude_if=lambda v: v is None
    )
    allocation_digest: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$", exclude_if=lambda v: v is None
    )
    exception_reason: str | None = Field(default=None, min_length=1, max_length=500)

    @model_validator(mode="after")
    def quote_shape(self):
        if self.quote is not None:
            valid = (
                self.quotes is None
                and self.allocation_digest is None
                and len(self.draft.lines) == 1
            )
        else:
            valid = (
                self.quotes is not None
                and self.allocation_digest is not None
                and (
                    len(self.quotes) == len(self.draft.lines)
                    and all(token is None or 1 <= len(token) <= 8192 for token in self.quotes)
                )
            )
        if not valid:
            raise ValueError("procurement_workspace_quote_shape_invalid")
        return self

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
                from core.assistant.draft_history import active_requirement

                state = await active_requirement(service, conn, subject, sid, row["version"])
                ref = await (
                    await conn.execute(
                        "SELECT request_id,request_kind,business_key,proposal_digest FROM "
                        "assistant_submissions WHERE session_id=%s ORDER BY created_at LIMIT 1",
                        (sid,),
                    )
                ).fetchone()
                yield conn, row, state, ref

    @staticmethod
    def pending_quantities(state):
        return [line["item_id"] for line in state.get("lines", []) if line.get("quantity") is None]

    @staticmethod
    def demand(state):
        if WorkspaceDraft.pending_quantities(state) or any(
            state.get(key)
            for key in ("quantity_pending", "budget_pending", "condition_pending", "ask")
        ):
            return None
        raw = state.get("draft")
        if not state.get("lines") and not state.get("item_id") and not raw:
            return None
        if raw:
            draft = Draft.model_validate(raw)
            if (
                draft.revision_of
                or not aligns(state, draft)
                or ("lines" not in state and len(draft.lines) != 1)
            ):
                return None
            if state.get("purpose") and state["purpose"] != draft.purpose:
                return None
        elif "lines" in state:
            draft = structured_draft(state)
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
            lines=[
                line.model_copy(update={"reuse": bool(reuse_mode(rule))})
                for line, rule in zip(draft.lines, state["lines"], strict=True)
            ]
            if "lines" in state
            else draft.lines,
            purpose=draft.purpose,
            budget_cents=state.get("budget_cents"),
            assignment_intent="buy_then_assign"
            if state.get("deferred_assignment")
            else "assign_now",
        )

    def view(self, row, state, ref):
        demand = self.demand(state) if not ref else None
        pending = self.pending_quantities(state) if not ref else []
        return {
            "version": row["version"],
            "draft": demand.view() if demand else None,
            "request_ref": {"kind": ref["request_kind"], "id": ref["request_id"]} if ref else None,
            "changed_fields": state.get("workspace_changed_fields", []),
            **({"structured": True} if demand and "lines" in state else {}),
            **({"pending_quantity_item_ids": pending} if pending else {}),
        }

    async def get(self):
        async with self.state() as (_, row, state, ref):
            return self.view(row, state, ref)

    def validate_edit(self, row, state, ref, body):
        self.conversations.version(row, body.expected_version)
        if not ref and self.pending_quantities(state):
            raise ApprovalError(409, "assistant_procurement_quantity_unresolved")
        original = self.demand(state)
        if (
            ref
            or not original
            or (
                original.assignment_intent != "buy_then_assign"
                and ("lines" not in state or len(original.lines) == 1)
            )
        ):
            raise ApprovalError(409, "assistant_procurement_workspace_not_editable")
        if (body.draft.assignment_intent, body.draft.budget_cents) != (
            original.assignment_intent,
            original.budget_cents,
        ):
            raise ApprovalError(409, "assistant_procurement_workspace_constraints_changed")
        validate_lines(body.draft.lines)
        if "lines" in state:
            self.edited_state(state, body.draft)
        elif len(body.draft.lines) != 1 or body.draft.lines[0].reuse != original.lines[0].reuse:
            raise ApprovalError(409, "assistant_procurement_workspace_constraints_changed")
        return original

    @staticmethod
    def edited_state(state, draft):
        return sync_saved_lines(dict(state), Draft(lines=draft.lines, purpose=draft.purpose))

    async def purchase(self, state, draft, approvals):
        require_resolved(state)
        conditions = proposal_preconditions(state)
        if conditions:
            await recheck_preconditions(approvals, self.subject, conditions, None)
        structured = "lines" in state
        if not structured and (state.get("reuse") or draft.lines[0].reuse):
            raise ApprovalError(409, "assistant_procurement_workspace_reuse_not_supported")
        department, lines, counts, condition, topup = await allocate(
            approvals,
            self.subject,
            self.edited_state(state, draft),
            draft.lines,
        )
        result = readiness(
            counts,
            lines,
            deferred=bool(state.get("deferred_assignment")),
            purpose=draft.purpose,
            condition_not_met=condition,
            topup_required=topup,
        )
        status = result["status"]
        if status != "ready":
            code = 422 if status == "purpose_pending" else 409
            raise ApprovalError(code, "assistant_procurement_" + status)
        return department, lines, counts

    @staticmethod
    def allocation_digest(draft, department, lines, *, branch=None):
        return digest(
            {
                "draft": draft.view(),
                "department_id": department,
                "lines": lines,
                **({"branch_epoch": branch} if branch is not None else {}),
            }
        )

    @staticmethod
    def uses_line_quotes(state, draft):
        return "lines" in state and (
            len(draft.lines) > 1 or bool(state["lines"][0].get("reuse") or draft.lines[0].reuse)
        )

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
            approvals = self.conversations.approvals.on_connection(conn)
            await approvals.require(self.subject, "approval.create")
            department, lines, counts = await self.purchase(state, body.draft, approvals)
            quotes = await fetch(body.draft, counts)
            total = sum(quote["total_cents"] for quote in quotes if quote is not None)
            if conditions := proposal_preconditions(state):
                await recheck_preconditions(approvals, self.subject, conditions, None, total=total)
            if not self.uses_line_quotes(state, body.draft):
                return quotes[0]
            return {
                "lines": [
                    {**count, "quote": quote} for count, quote in zip(counts, quotes, strict=True)
                ],
                "total_cents": total,
                "allocation_digest": self.allocation_digest(
                    body.draft, department, lines, branch=state.get("branch_epoch")
                ),
            }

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
            service.safe({"purpose": body.draft.purpose, "exception_reason": body.exception_reason})
            if (
                body.draft.budget_cents is not None
                and body.expected_total_cents > body.draft.budget_cents
            ):
                raise ApprovalError(409, "assistant_procurement_over_budget")
            approvals = service.approvals.on_connection(conn)
            await approvals.require(subject, "approval.create")
            department, lines, counts = await self.purchase(state, body.draft, approvals)
            if conditions := proposal_preconditions(state):
                await recheck_preconditions(
                    approvals, subject, conditions, None, total=body.expected_total_cents
                )
            if self.uses_line_quotes(state, body.draft):
                if body.quotes is None or body.allocation_digest != self.allocation_digest(
                    body.draft, department, lines, branch=state.get("branch_epoch")
                ):
                    raise ApprovalError(409, "assistant_procurement_draft_or_inventory_changed")
                quotes = body.quotes
            elif body.quote is not None:
                quotes = [body.quote]
            else:
                raise ApprovalError(422, "procurement_workspace_quote_shape_invalid")
            for line, count, quote in zip(lines, counts, quotes, strict=True):
                if bool(count["purchase"]) != bool(quote):
                    raise ApprovalError(409, "procurement_explicit_quote_confirmation_required")
                if quote:
                    line["quote"] = quote
            result = await create(approvals, action_id, lines)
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
        saved = Draft(lines=draft.lines, purpose=draft.purpose).model_dump(mode="json")
        state = self.edited_state(state, draft)
        if "lines" not in state:
            line = draft.lines[0]
            state.update(item_id=line.item_id, quantity=line.quantity)
        else:
            saved = {
                **saved,
                **(state.get("draft") or {}),
                "lines": saved["lines"],
                "purpose": draft.purpose,
            }
            if len(draft.lines) == 1:
                current = state["lines"][0]
                for key in ("item_id", "quantity", "assignee_ids", "reuse", "topup", "topup_limit"):
                    if key in state:
                        state[key] = current.get(key)
        state.update(purpose=draft.purpose, draft=saved)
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
