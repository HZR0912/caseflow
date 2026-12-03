"""Deterministic planning and draft reduction for untrusted procurement proposals."""

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Literal

from core.assistant.procurement_interpreter import (
    AddLineOp,
    AskInquiryOp,
    ConversationalOp,
    DomainOp,
    RemoveLineOp,
    RequestQuoteOp,
    RouteOtherBusinessOp,
    SetDraftMetaOp,
    TurnProposal,
    UpdateLineOp,
    WithdrawProcurementOp,
)

_WRITE_ORDER = (
    SetDraftMetaOp,
    RemoveLineOp,
    UpdateLineOp,
    AddLineOp,
    WithdrawProcurementOp,
    RequestQuoteOp,
)
_IRREVERSIBLE = (WithdrawProcurementOp, RequestQuoteOp)
_REUSE_FIELDS = ("reuse_mode", "shortfall_policy", "topup_limit")


@dataclass(frozen=True)
class SanitizedPlan:
    ordered_write_ops: list[DomainOp]
    inquiries: list[AskInquiryOp]
    policy_inquiries: list[AskInquiryOp]
    conversational_ops: list[ConversationalOp]
    routing_ops: list[RouteOtherBusinessOp]
    has_write_op: bool
    requires_procurement_admit: bool
    recipients_to_check: list[str]
    conflict_clarify: bool
    conflict_reason: str | None
    requested_quote: bool
    requested_withdraw: bool
    suppress_irreversible: bool
    suppressed_irreversible_ops: list[WithdrawProcurementOp | RequestQuoteOp]


@dataclass(frozen=True)
class ReduceResult:
    draft: dict[str, Any]
    pending_item_line_id: str | None = None
    ask_type: Literal["item", "quantity", "line", "assignees", "budget", "withdrawn"] | None = None
    invalid_item_id: str | None = None
    hard_condition: bool = False


def _target_index(
    op: UpdateLineOp | RemoveLineOp, lines: Sequence[dict[str, Any]], *, implicit: bool
) -> int | None:
    if op.target_line_id is None and op.target_item_id is None:
        return 0 if implicit and len(lines) == 1 else None
    matches = [
        i
        for i, line in enumerate(lines)
        if (op.target_line_id is None or line.get("line_id") == op.target_line_id)
        and (op.target_item_id is None or line.get("item_id") == op.target_item_id)
    ]
    return matches[0] if len(matches) == 1 else None


def _conflict(ops: Sequence[DomainOp], lines: Sequence[dict[str, Any]]) -> str | None:
    if any(isinstance(op, WithdrawProcurementOp) and op.scope == "purchase" for op in ops):
        if any(isinstance(op, RequestQuoteOp) for op in ops):
            return "withdrawal_with_quote"
        if any(isinstance(op, _WRITE_ORDER[:4]) for op in ops):
            return "withdrawal_with_draft_edit"
    updates = [op for op in ops if isinstance(op, UpdateLineOp)]
    removals = [op for op in ops if isinstance(op, RemoveLineOp)]
    for update in updates:
        update_index = _target_index(update, lines, implicit=True)
        for remove in removals:
            if (
                (
                    update.target_line_id is not None
                    and update.target_line_id == remove.target_line_id
                )
                or (
                    update.target_item_id is not None
                    and update.target_item_id == remove.target_item_id
                )
                or (
                    update_index is not None
                    and update_index == _target_index(remove, lines, implicit=True)
                )
            ):
                return "update_and_remove_same_line"
    return None


def sanitize_and_order_ops(
    proposal: TurnProposal,
    *,
    draft: dict[str, Any] | None = None,
    validation_denied: bool = False,
    missing_slots: bool = False,
) -> SanitizedPlan:
    """Plan a turn. The caller must admit writes and check all recipients before any inquiry.

    Re-plan with the trusted validation and slot results before dispatching a
    withdrawal or quote. A denial removes *all* writes, not just side effects.
    """
    # Phase 0: detect contradictory writes and strip greetings from business turns.
    ops = proposal.ops
    conflict_reason = _conflict(ops, _existing_lines(draft or {}))
    has_business = any(not isinstance(op, ConversationalOp) for op in ops)
    conversation = [
        op
        for op in ops
        if isinstance(op, ConversationalOp) and (not has_business or op.op != "chitchat")
    ]

    # Phase 1: collect the entire authorization boundary, even for a suppressed plan.
    has_write = any(isinstance(op, _WRITE_ORDER) for op in ops)
    inquiries = [op for op in ops if isinstance(op, AskInquiryOp)]
    routing = [op for op in ops if isinstance(op, RouteOtherBusinessOp)]
    recipients = list(
        dict.fromkeys(
            token
            for op in ops
            if isinstance(op, (AddLineOp, UpdateLineOp))
            for token in op.recipients or ()
        )
    )

    # Phases 2 and 3: shared metadata, then deletes, edits and additions.
    reversible = [op for cls in _WRITE_ORDER[:4] for op in ops if isinstance(op, cls)]

    # Phase 4: separately expose original requests, including those that cannot run.
    irreversible = [op for op in ops if isinstance(op, _IRREVERSIBLE)]
    suppress = bool(
        inquiries
        or conversation
        or routing
        or conflict_reason
        or validation_denied
        or missing_slots
    )
    return SanitizedPlan(
        ordered_write_ops=(
            []
            if conflict_reason or validation_denied
            else [*reversible, *([] if suppress else irreversible)]
        ),
        inquiries=inquiries,
        policy_inquiries=[op for op in inquiries if op.topic == "policy"],
        conversational_ops=conversation,
        routing_ops=routing,
        has_write_op=has_write,
        requires_procurement_admit=has_write,
        recipients_to_check=recipients,
        conflict_clarify=conflict_reason is not None,
        conflict_reason=conflict_reason,
        requested_quote=any(isinstance(op, RequestQuoteOp) for op in irreversible),
        requested_withdraw=any(isinstance(op, WithdrawProcurementOp) for op in irreversible),
        suppress_irreversible=suppress,
        suppressed_irreversible_ops=irreversible if suppress else [],
    )


def _existing_lines(draft: dict[str, Any]) -> list[dict[str, Any]]:
    if isinstance(lines := draft.get("lines"), list):
        return lines
    saved = draft.get("draft") or {}
    if not saved.get("revision_of") and isinstance(lines := saved.get("lines"), list):
        return deepcopy(lines)
    return []


def _assign_line_ids(lines: list[dict[str, Any]], next_seq: int) -> int:
    reserved = set()
    for line in lines:
        line_id = line.get("line_id") or ""
        suffix = line_id[1:]
        if line_id.startswith("L") and suffix.isascii() and suffix.isdecimal():
            next_seq = max(next_seq, int(suffix) + 1)
    for line in lines:
        if not line.get("line_id") or line["line_id"] in reserved:
            line["line_id"] = f"L{next_seq}"
            next_seq += 1
        reserved.add(line["line_id"])
    return next_seq


def _explicit(op: DomainOp, field: str) -> Any:
    return getattr(op, field) if field in op.model_fields_set else None


def _edit_line(
    line: dict[str, Any], op: AddLineOp | UpdateLineOp, assignees: Mapping[str, list[str]]
) -> bool:
    if (quantity := _explicit(op, "quantity")) is not None:
        line.update(
            quantity=quantity if 1 <= quantity <= 10 else None,
            quantity_pending=not 1 <= quantity <= 10,
        )
    for field in _REUSE_FIELDS:
        if (value := _explicit(op, field)) is not None:
            line[field] = value
    recipients = _explicit(op, "recipients")
    if recipients is not None:
        if any(not assignees.get(token) for token in recipients):
            return False
        append = isinstance(op, UpdateLineOp) and op.recipients_mode == "append"
        current = line.get("assignee_ids", []) if append else []
        line["assignee_ids"] = list(
            dict.fromkeys(
                [*current, *(person for token in recipients for person in assignees[token])]
            )
        )
    return True


def _hard_condition(line: dict[str, Any]) -> bool:
    return (
        line.get("reuse_mode", line.get("reuse")) == "required"
        or line.get("shortfall_policy") == "block"
    )


def reduce_procurement_draft(
    draft: dict[str, Any] | None,
    ops: Sequence[DomainOp],
    *,
    catalog: Sequence[dict[str, Any]] | Mapping[str, Any],
    resolved_assignees_map: Mapping[str, list[str]] | None = None,
) -> ReduceResult:
    """Apply ordered, admitted draft edits without mutating input or dispatching effects.

    Mapping catalogs are keyed by SKU. The assignee map is keyed by original
    recipient token and contains only IDs already validated by the caller.
    """
    state = deepcopy(draft) if draft is not None else {}
    lines = _existing_lines(state)
    if state.get("intent") == "withdrawn":
        return ReduceResult(
            state, ask_type="withdrawn", hard_condition=any(map(_hard_condition, lines))
        )

    catalog_ids = (
        set(catalog) if isinstance(catalog, Mapping) else {row["item_id"] for row in catalog}
    )
    assignees = resolved_assignees_map or {}
    next_seq = _assign_line_ids(lines, state.get("next_line_seq", 1))
    # All target selectors refer to the scoreboard at turn start, not to a
    # line's position or SKU after another operation in the same turn.
    targets = [dict(line) for line in lines]
    by_id = {line["line_id"]: line for line in lines}
    implicit = not any(isinstance(op, AddLineOp) for op in ops)
    unknown_target = unresolved_assignees = invalid_budget = False
    invalid_item_id = None
    for op in ops:
        if isinstance(op, SetDraftMetaOp):
            for field in ("purpose", "deferred_assignment"):
                if (value := _explicit(op, field)) is not None:
                    state[field] = value
            if (budget := _explicit(op, "budget_cents")) is not None:
                if budget >= 0:
                    state.update(budget_cents=budget, budget_pending=False)
                else:
                    invalid_budget = True
        elif isinstance(op, AddLineOp):
            item_id = op.item_id
            if item_id is not None and item_id not in catalog_ids:
                if invalid_item_id is None:
                    invalid_item_id = item_id
                item_id = None
            line = {
                "line_id": f"L{next_seq}",
                "item_id": item_id,
                "quantity": None,
                "assignee_ids": [],
                "reuse_mode": "none",
                "shortfall_policy": "unspecified",
                "topup_limit": None,
            }
            next_seq += 1
            unresolved_assignees |= not _edit_line(line, op, assignees)
            lines.append(line)
        elif isinstance(op, (UpdateLineOp, RemoveLineOp)):
            index = _target_index(op, targets, implicit=implicit or isinstance(op, RemoveLineOp))
            line = by_id.get(targets[index]["line_id"]) if index is not None else None
            if line is None:
                unknown_target = True
            elif isinstance(op, RemoveLineOp):
                lines.remove(line)
                del by_id[line["line_id"]]
            else:
                if (item_id := _explicit(op, "new_item_id")) is not None:
                    if item_id in catalog_ids:
                        line["item_id"] = item_id
                    elif invalid_item_id is None:
                        invalid_item_id = item_id
                unresolved_assignees |= not _edit_line(line, op, assignees)

    pending_item = next((line["line_id"] for line in lines if line.get("item_id") is None), None)
    quantity_pending = any(line.get("quantity_pending") for line in lines)
    for line in lines:
        line["hard_condition"] = _hard_condition(line)
    hard_condition = any(line["hard_condition"] for line in lines)
    state.update(
        lines=lines,
        next_line_seq=next_seq,
        quantity_pending=quantity_pending,
        hard_condition=hard_condition,
    )

    ask = None
    if pending_item is not None or invalid_item_id is not None:
        ask = "item"
    elif unknown_target:
        ask = "line"
    elif quantity_pending or any(line.get("quantity") is None for line in lines):
        ask = "quantity"
    elif unresolved_assignees:
        ask = "assignees"
    elif invalid_budget or state.get("budget_pending"):
        ask = "budget"
    return ReduceResult(state, pending_item, ask, invalid_item_id, hard_condition)
