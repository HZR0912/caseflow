"""Rebuild an ordinary requirement from intent, never from a historical approval."""

import re

import httpx
from psycopg import OperationalError

from core.assistant.procurement_goal import PREDICATES, RECHECK, RESTORED, requirement_ask
from core.errors import ApprovalError


async def current_roster(subject, approvals):
    from apps.api.procurement import procurement_chat_directory

    try:
        roster = await procurement_chat_directory(subject, approvals)
    except (httpx.HTTPError, OperationalError, TimeoutError) as exc:
        raise ApprovalError(503, "assistant_procurement_directory_unavailable") from exc
    selectable_assignee_ids(roster)
    return roster


def selectable_assignee_ids(roster):
    if (
        not isinstance(roster, dict)
        or not isinstance(roster.get("department_id"), str)
        or not roster["department_id"]
        or not isinstance(roster.get("items"), list)
        or any(
            not isinstance(row, dict)
            or not isinstance(row.get("id"), str)
            or not isinstance(row.get("department_id"), str)
            for row in roster["items"]
        )
    ):
        raise ApprovalError(503, "assistant_procurement_directory_unavailable")
    return {row["id"] for row in roster["items"] if row["department_id"] == roster["department_id"]}


def line_number(value):
    return (
        int(value[1:])
        if isinstance(value, str) and re.fullmatch(r"L[1-9][0-9]{0,17}", value)
        else 0
    )


def assign_line_ids(lines, next_seq):
    next_seq = (
        max(1, next_seq, *(line_number(line.get("line_id")) + 1 for line in lines))
        if lines
        else max(1, next_seq)
    )
    seen = set()
    for line in lines:
        key = line.get("line_id")
        if not line_number(key) or key in seen:
            key = line["line_id"] = f"L{next_seq}"
            next_seq += 1
        seen.add(key)
    return next_seq


def reuse_mode(*sources):
    if any(
        src.get("reuse") == "required"
        or src.get("reuse_mode") == "required"
        or src.get("shortfall_policy") == "block"
        or src.get("hard_condition") is True
        for src in sources
    ):
        return "required"
    if any(
        src.get("reuse") in (True, "preferred")
        or src.get("reuse_mode") == "preferred"
        or src.get("topup") in ("fixed", "fill")
        or src.get("shortfall_policy") in ("topup_fixed", "topup_fill")
        for src in sources
    ):
        # An old top-up grant implies reuse first, not permission to buy without it.
        return "preferred"
    return None


def _integer(value, low=0, high=None):
    return type(value) is int and value >= low and (high is None or value <= high)


def _sources(target):
    saved = target.get("draft") or {}
    aliases = [] if saved.get("revision_of") else saved.get("lines") or []
    if "lines" in target:
        lines = [dict(line) for line in target["lines"]]
    elif aliases:
        lines = [dict(line) for line in aliases]
        if len(lines) == 1 and target.get("item_id") in (None, lines[0].get("item_id")):
            lines[0].update(
                {
                    key: target[key]
                    for key in ("item_id", "quantity", "assignee_ids", "line_id")
                    if key in target
                }
            )
    elif target.get("item_id") or (
        target.get("pending_line") is None
        and (target.get("quantity") is not None or target.get("quantity_pending"))
    ):
        lines = [dict(target)]
    else:
        lines = []
    pending = target.get("pending_line")
    if isinstance(pending, dict) and not any(not line.get("item_id") for line in lines):
        lines.append({**pending, "item_id": None})
    for line in lines:
        item = line.get("item_id")
        related = [alias for alias in aliases if item and alias.get("item_id") == item]
        if item and (
            target.get("item_id") == item or (len(lines) == 1 and not target.get("item_id"))
        ):
            # Top level is also an alias on old single-line states.
            # A boolean hard_condition on structured states aggregates all lines.
            related.append(
                {
                    key: value
                    for key, value in target.items()
                    if key != "hard_condition" or "lines" not in target
                }
            )
        yield line, related


def _clean_line(line, related, allowed):
    item = line.get("item_id")
    quantity = line.get("quantity")
    ids = line.get("assignee_ids") or []
    kept = list(dict.fromkeys(pid for pid in ids if isinstance(pid, str) and pid in allowed))
    clean = {
        "item_id": item if isinstance(item, str) and 0 < len(item) <= 64 else None,
        "quantity": quantity if _integer(quantity, 1, 10) else None,
        "assignee_ids": kept,
    }
    if line_number(line.get("line_id")):
        clean["line_id"] = line["line_id"]
    mode = reuse_mode(line, *related)
    if mode:
        clean["reuse"] = mode
    clean["hard_condition"] = mode == "required"
    if clean["hard_condition"]:
        clean[RECHECK] = True
    if len(kept) != len(ids) or line.get("restore_assignees_pending"):
        clean["restore_assignees_pending"] = True
    return clean


def _predicates(target):
    predicates = []
    for raw in [
        *(target.get(PREDICATES) or []),
        *(target.get("investigation_preconditions") or []),
    ]:
        kind = raw.get("kind")
        if (
            kind == "min_available"
            and isinstance(raw.get("item_id"), str)
            and _integer(raw.get("required"), 1)
        ):
            predicate = {"kind": kind, "item_id": raw["item_id"], "required": raw["required"]}
        elif kind == "below_approval_threshold":
            predicate = {"kind": kind}
        else:
            predicate = {"kind": "unspecified"}
        if predicate not in predicates:
            predicates.append(predicate)
    unresolved = (
        target.get("investigation_required")
        or target.get("condition_pending")
        or any(line.get("condition_pending") for line, _ in _sources(target))
    )
    if unresolved and not predicates:
        predicates.append({"kind": "unspecified"})
    if (
        target.get("intent") == "conditional"
        and not predicates
        and not any(reuse_mode(line, *related) == "required" for line, related in _sources(target))
    ):
        predicates.append({"kind": "unspecified"})
    return predicates


def rebuild_requirement_state(*, current, target, roster, next_line_seq):
    """Project verified current/target snapshots into a new, explicitly managed draft."""
    allowed = selectable_assignee_ids(roster)
    lines = [_clean_line(line, related, allowed) for line, related in _sources(target)]
    high_water = max(
        next_line_seq,
        *(snapshot.get("next_line_seq") or 1 for snapshot in (current, target)),
        *(line_number(line.get("line_id")) + 1 for line, _ in _sources(current)),
    )
    seq = assign_line_ids(lines, high_water)
    state = {RESTORED: True, "lines": lines, "next_line_seq": seq}
    if pending := next((line for line in lines if not line["item_id"]), None):
        state["pending_line"] = dict(pending)
    predicates = _predicates(target)
    hard = bool(predicates) or any(line.get(RECHECK) for line in lines)
    if hard:
        state.update({RECHECK: True, "hard_condition": True})
    if predicates:
        state[PREDICATES] = predicates
    if current.get("intent") == "withdrawn" or target.get("intent") == "withdrawn":
        state["intent"] = "withdrawn"
    elif hard:
        state["intent"] = "conditional"
    elif lines or target.get("intent") == "start":
        state["intent"] = "start"
    if target.get("deferred_assignment") is True:
        state["deferred_assignment"] = True
    saved = target.get("draft") or {}
    purpose = target.get("purpose", "" if saved.get("revision_of") else saved.get("purpose"))
    if isinstance(purpose, str) and purpose.strip():
        state["purpose"] = purpose[:500]
    caps = [snapshot.get("budget_cents") for snapshot in (current, target)]
    if cap := [value for value in caps if _integer(value)]:
        state["budget_cents"] = min(cap)
    if current.get("budget_pending") or target.get("budget_pending"):
        state["budget_pending"] = True
    state["quantity_pending"] = any(line["quantity"] is None for line in lines)
    state["assignees_over_quantity"] = any(
        line["quantity"] is not None and len(line["assignee_ids"]) > line["quantity"]
        for line in lines
    )
    if len(lines) == 1 and lines[0]["item_id"]:
        state.update(
            {
                key: lines[0][key]
                for key in ("item_id", "quantity", "assignee_ids", "reuse")
                if key in lines[0]
            }
        )
        state["assignee_ids"] = list(state["assignee_ids"])
    if ask := requirement_ask(state):
        state["ask"] = ask
        if ask["type"] in ("assignees", "purpose"):
            state["pending_question"] = ask["type"]
    return state
