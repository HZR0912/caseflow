"""Restricted line commands for ordinary, unsubmitted assistant drafts."""

from typing import Annotated, Literal

import httpx
from pydantic import Field, StrictBool, model_validator

from core.assistant import draft_history
from core.assistant import procurement_conversation as conversation
from core.assistant.contracts import Turn
from core.assistant.procurement_goal import PREDICATES, RESTORED
from core.assistant.procurement_interpreter import AddLineOp, RemoveLineOp, UpdateLineOp
from core.assistant.restore_rules import assign_line_ids, reuse_mode, selectable_assignee_ids
from core.errors import ApprovalError
from core.graph.contracts import StrictModel

LineID = Annotated[str, Field(pattern=r"^L[1-9][0-9]{0,17}$")]
AssigneeID = Annotated[str, Field(min_length=1, max_length=100)]
_MAX_LINES = 5
_INVALID = "assistant_procurement_draft_invalid"
_UNAVAILABLE = "assistant_procurement_line_edit_unavailable"


class Add(StrictModel):
    op: Literal["add"]
    item_id: str = Field(min_length=1, max_length=64)
    quantity: int = Field(strict=True, ge=1, le=10)
    assignee_ids: list[AssigneeID] = Field(max_length=10)
    reuse: StrictBool = False


class Update(StrictModel):
    op: Literal["update"]
    line_id: LineID
    item_id: str | None = Field(default=None, min_length=1, max_length=64)
    quantity: int | None = Field(default=None, strict=True, ge=1, le=10)
    assignee_ids: list[AssigneeID] | None = Field(default=None, max_length=10)
    reuse: StrictBool | None = None

    @model_validator(mode="after")
    def fields_present(self):
        fields = self.model_dump(exclude={"op", "line_id"}, exclude_unset=True)
        if not fields or any(value is None for value in fields.values()):
            raise ValueError("line_edit_fields_required")
        if "reuse" in fields and self.reuse is not False:
            raise ValueError("line_edit_reuse_must_be_false")
        return self


class Remove(StrictModel):
    op: Literal["remove"]
    line_id: LineID


class Command(StrictModel):
    edits: list[Annotated[Add | Update | Remove, Field(discriminator="op")]] = Field(
        max_length=2 * _MAX_LINES - 1
    )
    purpose: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def distinct_edits(self):
        targets = [edit.line_id for edit in self.edits if not isinstance(edit, Add)]
        if (
            (not self.edits and self.purpose is None)
            or ("purpose" in self.model_fields_set and self.purpose is None)
            or len(set(targets)) != len(targets)
        ):
            raise ValueError("invalid_line_edit_command")
        return self


class EditTurn(Turn):
    procurement_line_edit: Command | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def exclusive_command(self):
        if self.procurement_line_edit and (self.facts or self.intake_key or self.routing_key):
            raise ValueError("line_edit_cannot_be_combined_with_other_turn_input")
        return self


_LINE_FIELDS = (
    "line_id",
    "item_id",
    "quantity",
    "quantity_pending",
    "assignee_ids",
    "reuse",
    "reuse_mode",
    "hard_condition",
    "shortfall_policy",
    "topup",
    "topup_limit",
    "department_roster_issue",
    "assignees_unmatched",
    "restore_assignees_pending",
)


def numbered(state, *, sequence_floor=1, materialize=False):
    """Project IDs without changing whether a consumer sees a legacy or structured draft."""
    if not state or (state.get("draft") or {}).get("revision_of"):
        return state
    explicit = state.get("lines")
    saved = state.get("draft") or {}
    legacy = explicit is None
    lines = explicit if not legacy else saved.get("lines") or []
    lines = [dict(line) for line in lines]
    if legacy and (
        state.get("item_id")
        or (not state.get("pending_line") and state.get("intent") in {"start", "conditional"})
    ):
        aliases = {k: state[k] for k in _LINE_FIELDS if k in state}
        if not lines:
            lines = [aliases]
        elif len(lines) == 1 and state.get("item_id") in {None, lines[0].get("item_id")}:
            lines[0].update(aliases)
    pending = state.get("pending_line")
    if isinstance(pending, dict) and not any(not line.get("item_id") for line in lines):
        lines.append({**pending, "item_id": None})
    if not lines:
        return state
    seq = assign_line_ids(lines, max(sequence_floor, draft_history.sequence(state)))
    result = {**state, "next_line_seq": seq}
    if not legacy or materialize:
        result["lines"] = lines
    if selected := next((line for line in lines if line.get("item_id")), None):
        if legacy:
            result["line_id"] = selected["line_id"]
    elif legacy and len(lines) == 1:
        result["line_id"] = lines[0]["line_id"]
    if isinstance(pending, dict):
        first_pending = next(line for line in lines if not line.get("item_id"))
        result["pending_line"] = {**pending, "line_id": first_pending["line_id"]}
    return result


def allowed(state, *, branch=False, batch=False, submitted=False):
    return not (
        branch
        or batch
        or submitted
        or state.get(RESTORED)
        or state.get("branch_epoch")
        or state.get("intent") in {"withdrawn", "conflict"}
        or (state.get("draft") or {}).get("revision_of")
    ) and bool(numbered(state, materialize=True).get("lines"))


def _duplicates(lines):
    # Compare exact pairs of stable IDs. An existing duplicate may be repaired in steps.
    return {
        (line["item_id"], frozenset((line["line_id"], other["line_id"])))
        for i, line in enumerate(lines)
        if line.get("item_id")
        for other in lines[i + 1 :]
        if other.get("item_id") == line["item_id"]
    }


async def apply(service, conn, subject, sid, row, prior, command, request):
    from apps.api.procurement import people

    branch = await draft_history.active_branch(conn, sid, row["version"])
    if not allowed(prior, branch=branch.version, batch=await draft_history.is_batch(conn, sid)):
        raise ApprovalError(409, _UNAVAILABLE)
    before = numbered(prior, materialize=True)
    originals = {line["line_id"]: line for line in before["lines"]}
    additions = [edit for edit in command.edits if isinstance(edit, Add)]
    if any(edit.line_id not in originals for edit in command.edits if not isinstance(edit, Add)):
        raise ApprovalError(409, "assistant_procurement_draft_requirement_changed")
    removal_count = sum(isinstance(edit, Remove) for edit in command.edits)
    if removal_count == len(originals):
        raise ApprovalError(409, "assistant_procurement_last_line_reset_required")
    if len(originals) - removal_count + len(additions) > _MAX_LINES:
        raise ApprovalError(409, _INVALID)
    added_items = {edit.item_id for edit in additions}
    if len(added_items) != len(additions) or added_items.intersection(
        line.get("item_id") for line in originals.values()
    ):
        raise ApprovalError(409, "assistant_procurement_line_duplicate")
    if request is None:
        raise ApprovalError(503, "assistant_procurement_catalog_unavailable")
    try:
        catalog = await conversation.authorized_catalog(request, subject)
    except (httpx.HTTPError, TimeoutError) as exc:
        raise ApprovalError(503, "assistant_procurement_catalog_unavailable") from exc
    catalog_ids = {line["item_id"] for line in catalog}
    directory = selectable_assignee_ids(await people(subject, service.approvals))
    ops, approved_ids = [], {}
    changed, removed, touched = {}, set(), set()
    for edit in command.edits:
        if isinstance(edit, Add):
            if edit.item_id not in catalog_ids:
                raise ApprovalError(409, _INVALID)
            ids = edit.assignee_ids
            if set(ids) - directory:
                raise ApprovalError(403, "assistant_procurement_recipient_scope_blocked")
            if len(ids) > edit.quantity or len(set(ids)) != len(ids):
                raise ApprovalError(422, _INVALID)
            approved_ids.update({pid: [pid] for pid in ids})
            ops.append(
                AddLineOp(
                    op="add_line",
                    item_id=edit.item_id,
                    quantity=edit.quantity,
                    recipients=ids,
                    reuse_mode="preferred" if edit.reuse else "none",
                )
            )
            continue
        touched.add(edit.line_id)
        old = originals[edit.line_id]
        selector = {"target_line_id": edit.line_id}
        if isinstance(edit, Remove):
            ops.append(RemoveLineOp(op="remove_line", **selector))
            removed.add(edit.line_id)
            continue
        fields = {}
        if edit.item_id is not None:
            if edit.item_id not in catalog_ids:
                raise ApprovalError(409, "assistant_procurement_item_required")
            fields["new_item_id"] = edit.item_id
        if edit.quantity is not None:
            fields["quantity"] = edit.quantity
        if edit.assignee_ids is not None:
            ids = edit.assignee_ids
            if set(ids) - directory:
                raise ApprovalError(403, "assistant_procurement_recipient_scope_blocked")
            if len(set(ids)) != len(ids):
                raise ApprovalError(422, _INVALID)
            fields["recipients"] = ids
            approved_ids.update({pid: [pid] for pid in ids})
            for key in ("department_roster_issue", "assignees_unmatched"):
                old.pop(key, None)
        hard = reuse_mode(old) == "required"
        if edit.reuse is False and hard:
            raise ApprovalError(409, "assistant_procurement_draft_requirement_changed")
        item_changed = edit.item_id is not None and edit.item_id != old.get("item_id")
        count_changed = edit.quantity is not None and edit.quantity != old.get("quantity")
        if item_changed or count_changed:
            changed[edit.line_id] = edit.item_id or old.get("item_id")
        if item_changed or count_changed or edit.reuse is False:
            mode = None if edit.reuse is False else reuse_mode(old)
            fields.update(
                reuse_mode=mode or "none", shortfall_policy="block" if hard else "unspecified"
            )
            for key in ("topup", "topup_limit"):
                old.pop(key, None)
        ops.append(UpdateLineOp(op="update_line", **selector, **fields))
    state = conversation.project_proposal(before, ops, catalog, approved_ids)
    untouched = originals.keys() - touched
    state["lines"] = [
        originals[line["line_id"]] if line["line_id"] in untouched else line
        for line in state["lines"]
    ]
    if command.purpose is not None:
        # Purpose is a user field, including an explicit empty value, not a resolver token.
        state["purpose"] = service.safe(command.purpose.strip())
    if _duplicates(state["lines"]) - _duplicates(before["lines"]):
        raise ApprovalError(409, "assistant_procurement_line_duplicate")
    if any(set(line.get("assignee_ids") or []) - directory for line in state["lines"]):
        raise ApprovalError(403, "assistant_procurement_recipient_scope_blocked")
    if command.edits or command.purpose is not None:
        state.pop("draft", None)
    for key in ("line_id", "reuse_mode", "shortfall_policy"):
        state.pop(key, None)
    if additions and not state.get("ask"):
        state["ask"] = conversation.proposal_ask(state, catalog)
    if state.get("assignees_over_quantity"):
        state["ask"] = conversation.proposal_ask(state, catalog, "assignees")
    elif any(line.get("department_roster_issue") for line in state["lines"]):
        state["ask"] = {"type": "assignees", "question": "请重新确认使用人名单。", "options": []}
    if _duplicates(state["lines"]):
        state["ask"] = {"type": "line", "question": "有重复商品，请按行更正或移除。", "options": []}
    # The reversible edit is not authorization to abandon an outstanding condition.
    stale = {originals[key].get("item_id") for key in (changed.keys() | removed)}
    remaining = {line["item_id"] for line in state["lines"] if line.get("item_id")}
    predicates = list(prior.get(PREDICATES) or [])
    surviving = []
    for condition in prior.get("investigation_preconditions", []):
        if condition["kind"] == "below_approval_threshold" and (changed or removed or additions):
            predicates.append({"kind": condition["kind"]})
        elif condition["kind"] == "min_available" and condition["item_id"] in stale:
            source = condition["item_id"]
            affected = {
                item for key, item in changed.items() if originals[key].get("item_id") == source
            }
            for item in sorted((affected | {source}) & remaining):
                predicates.append(
                    {"kind": "min_available", "item_id": item, "required": condition["required"]}
                )
        else:
            surviving.append(condition)
    if surviving:
        state["investigation_preconditions"] = surviving
    else:
        state.pop("investigation_preconditions", None)
    if prior.get("investigation_required"):
        pending = set(prior.get("investigation_pending_items") or [])
        pending = ((pending | set(changed.values()) | added_items) & remaining) or remaining
        if pending:
            state["investigation_required"] = True
            state["investigation_pending_items"] = sorted(pending)
        else:
            state.pop("investigation_required", None)
            state.pop("investigation_pending_items", None)
            predicates.append({"kind": "unspecified"})
    if predicates:
        state[PREDICATES] = predicates
    if predicates or state.get("investigation_required"):
        state["ask"] = {
            "type": "condition",
            "question": "采购内容已变更，请重新核验采购条件。",
            "options": [],
        }
    if prior.get("condition_pending"):
        state["condition_pending"] = True
        state["ask"] = {"type": "condition", "question": "请明确并核验原采购条件。", "options": []}
    return state, (state.get("ask") or {}).get(
        "question"
    ) or "已更新采购草稿。本轮未取正式报价或提交申请。"
