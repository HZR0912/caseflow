"""Ordinary assistant drafts: allocate current stock before requesting any supplier quote."""

from typing import Annotated

from pydantic import Field, ValidationError

from core.assistant.procurement_goal import RESTORED, catalog_matches, require_resolved
from core.assistant.procurement_readiness import REASONS, readiness
from core.assistant.restore_rules import assign_line_ids, reuse_mode, selectable_assignee_ids
from core.errors import ApprovalError
from core.graph.contracts import StrictModel
from core.procurement import supplier


class DraftLine(StrictModel):
    item_id: str = Field(min_length=1, max_length=64)
    quantity: int = Field(strict=True, ge=1, le=10)
    assignee_ids: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(max_length=10)
    reuse: bool = False


class Draft(StrictModel):
    lines: list[DraftLine] = Field(min_length=1, max_length=5)
    purpose: str = Field(default="", max_length=500)
    exception_reason: str = Field(default="", max_length=500)
    revision_of: str = Field(default="", max_length=100)
    payment_proof: str | None = Field(
        default=None, pattern="^[0-9a-f]{64}$", exclude_if=lambda v: v is None
    )


def validate_lines(lines):
    if len({line.item_id for line in lines}) != len(lines) or any(
        len(set(line.assignee_ids)) != len(line.assignee_ids)
        or len(line.assignee_ids) > line.quantity
        for line in lines
    ):
        raise ApprovalError(422, "assistant_procurement_draft_invalid")


def structured_draft(state):
    return Draft(
        lines=[
            DraftLine(
                item_id=line["item_id"],
                quantity=line["quantity"],
                assignee_ids=line["assignee_ids"],
                reuse=bool(line.get("reuse")),
            )
            for line in state["lines"]
        ],
        purpose=state.get("purpose", ""),
    )


def sync_saved_lines(state, draft):
    """Apply an explicit ordinary draft edit without taking rule grants from the draft."""
    if "lines" not in state:
        return state
    draft = Draft.model_validate(draft)
    if draft.revision_of:
        return state
    validate_lines(draft.lines)
    previous = state["lines"]
    ids = [line.item_id for line in draft.lines]
    if ids[: len(previous)] != [line["item_id"] for line in previous]:
        raise ApprovalError(409, "assistant_procurement_draft_requirement_changed")
    synced = []
    for idx, line in enumerate(draft.lines):
        old = previous[idx] if idx < len(previous) else {}
        fields = line.model_dump(exclude={"reuse"})
        new = {**old, **fields}
        if line.assignee_ids != old.get("assignee_ids"):
            if old.get("department_roster_issue"):
                new.pop("department_roster_issue", None)
                new.pop("assignees_unmatched", None)
            if len(line.assignee_ids) == line.quantity:
                new.pop("restore_assignees_pending", None)
        # Completing a previously unspecified roster does not change an existing selection.
        changed = old.get("quantity") != line.quantity or (
            bool(old.get("assignee_ids")) and old["assignee_ids"] != line.assignee_ids
        )
        keys = ("reuse", "reuse_mode", "shortfall_policy", "topup", "topup_limit")
        # Older single-line requirements mirror these fields at the top level.
        mirror = (
            {key: state[key] for key in keys if key in state}
            if idx == 0 and len(previous) == 1 and state.get("item_id") in (None, line.item_id)
            else {}
        )
        mode = reuse_mode(old, mirror)
        if mode == "required" and reuse_mode(old) != "required":
            new["reuse"] = "required"
        elif line.reuse and reuse_mode(old) is None:
            new["reuse"] = "preferred"
            changed = True
        if not line.reuse and mode == "preferred":
            for key in keys:
                new.pop(key, None)
            for key in mirror:
                state.pop(key, None)
        elif old and changed:
            new.update(topup="none", topup_limit=None)
        synced.append(new)
    state["lines"] = synced
    if state.get(RESTORED):
        state["next_line_seq"] = assign_line_ids(synced, state["next_line_seq"])
    return state


def save(state, raw):
    try:
        draft = Draft.model_validate_json(raw)
    except (TypeError, ValidationError) as exc:
        raise ApprovalError(422, "assistant_procurement_draft_invalid") from exc
    validate_lines(draft.lines)
    if not draft.revision_of:
        if "lines" in state:
            require_resolved(sync_saved_lines(dict(state), draft))
        else:
            require_resolved(state)
            if not aligns(state, draft):
                raise ApprovalError(409, "assistant_procurement_draft_requirement_changed")
    return draft.model_dump(mode="json")


def aligns(state, draft):
    if "lines" in state:
        return [line.model_dump(exclude={"reuse"}) for line in draft.lines] == [
            {key: line[key] for key in ("item_id", "quantity", "assignee_ids")}
            for line in state["lines"]
        ]
    if not state.get("intent") and state.get("quantity") is None:
        return True
    if state.get("quantity") is not None and (
        len(draft.lines) != 1 or draft.lines[0].quantity != state["quantity"]
    ):
        return False
    return not state.get("item_id") or (draft.lines[0].item_id == state["item_id"])


async def inventory(service, subject, *, item_id=None):
    from apps.api.procurement import read_available_licenses

    rows, complete = await read_available_licenses(subject, service, item_id=item_id)
    if not complete:
        raise ApprovalError(503, "assistant_procurement_inventory_incomplete")
    return rows


async def check_condition(service, subject, state):
    from apps.api.procurement import people

    item_id = state.get("item_id")
    if not item_id:
        raise ApprovalError(409, "assistant_procurement_item_required")
    department = (await people(subject, service))["department_id"]
    stock = await inventory(service, subject, item_id=item_id)
    return {
        "available": sum(
            order["available"] for order in stock if order["department_id"] == department
        ),
        "required": state.get("quantity") or 1,
    }


async def resolve_condition_item(request, subject, text, selected):
    import httpx
    from apps.api.procurement import get_settings_dep, get_supplier_access

    try:
        async for access in get_supplier_access(request, get_settings_dep(request), subject):
            catalog = await supplier.catalog(access.client, access.base_url, access.bearer)
    except (httpx.HTTPError, TimeoutError) as exc:
        raise ApprovalError(503, "assistant_procurement_catalog_unavailable") from exc
    matches = catalog_matches(text, [item.model_dump(mode="json") for item in catalog])
    ids = {item["item_id"] for item in matches}
    if not selected and len(ids) == 1:
        return next(iter(ids))
    if selected and selected in {item.item_id for item in catalog} and (not ids or selected in ids):
        return selected
    raise ApprovalError(409, "assistant_procurement_item_required")


def previous_plan(payload):
    manifest = payload.get("preview", {}).get("manifest") or {}
    if not manifest:
        return None
    totals = {}
    for key, source in (("reuse", "reused_licenses"), ("purchase", "items")):
        for line in manifest.get(source, []):
            count = totals.setdefault(
                line["item_id"], {"item_id": line["item_id"], "reuse": 0, "purchase": 0}
            )
            count[key] += line["quantity"]
    return {"lines": list(totals.values()), "total_cents": manifest["total_cents"]}


async def check_preconditions(service, subject, state, *, total=None):
    from core.assistant.procurement_conversation import (
        proposal_preconditions,
        recheck_preconditions,
    )

    if conditions := proposal_preconditions(state):
        await recheck_preconditions(service, subject, conditions, None, total=total)


async def plan(service, subject, state, *, read_only=False):
    require_resolved(state)
    await check_preconditions(service, subject, state)
    ask = state.get("ask")
    if (
        ask
        and ask.get("type") not in {"purpose", "assignees"}
        and not (state.get(RESTORED) and state.get("lines") == [] and not state.get("draft"))
    ):
        raise ApprovalError(409, "assistant_procurement_clarification_required")
    if state.get("draft") and not state["draft"].get("revision_of"):
        draft = Draft.model_validate(state["draft"])
    elif (read_only or state.get(RESTORED)) and state.get("lines"):
        draft = structured_draft(state)
    elif read_only and state.get("item_id") and state.get("quantity"):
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
        raise ApprovalError(409, "assistant_procurement_draft_required")
    if not aligns(state, draft):
        raise ApprovalError(409, "assistant_procurement_draft_requirement_changed")
    department, lines, counts, condition, topup = await allocate(
        service, subject, state, draft.lines
    )
    result = readiness(
        counts,
        lines,
        deferred=bool(state.get("deferred_assignment")),
        purpose=draft.purpose,
        condition_not_met=condition,
        topup_required=topup,
    )
    return draft, department, lines, {**result, "lines": counts}


async def allocate(service, subject, state, draft_lines):
    """Select reusable seats only for the corresponding product and department."""
    from apps.api.procurement import people

    from core.assistant.restore_rules import current_roster

    validate_lines(draft_lines)
    directory = (
        await current_roster(subject, service)
        if state.get(RESTORED)
        else await people(subject, service)
    )
    allowed = selectable_assignee_ids(directory)
    department = directory["department_id"]
    if any(not set(line.assignee_ids) <= allowed for line in draft_lines):
        raise ApprovalError(403, "procurement_assignee_forbidden")
    structured = "lines" in state
    rules = state["lines"] if structured else [state] * len(draft_lines)
    wants_reuse = [
        bool(reuse_mode(rule) or (not structured and line.reuse))
        for rule, line in zip(rules, draft_lines, strict=True)
    ]
    stock = await inventory(service, subject) if any(wants_reuse) else []
    lines, counts = [], []
    for line, reuse_wanted in zip(draft_lines, wants_reuse, strict=True):
        available = (
            [
                order
                for order in stock
                if (order["department_id"] == department and order["item_id"] == line.item_id)
            ]
            if reuse_wanted
            else []
        )
        reuse = min(line.quantity, sum(order["available"] for order in available))
        remaining = list(line.assignee_ids)
        allocations = []
        for order in available:
            assigned, remaining = remaining[: order["available"]], remaining[order["available"] :]
            if assigned:
                allocations.append({"order_id": order["order_id"], "assignee_ids": assigned})
        lines.append(
            {
                "item_id": line.item_id,
                "quantity": line.quantity,
                "assignee_ids": line.assignee_ids,
                **({"reuse_allocations": allocations} if allocations else {}),
            }
        )
        counts.append(
            {
                "item_id": line.item_id,
                "quantity": line.quantity,
                "reuse": reuse,
                "purchase": line.quantity - reuse,
            }
        )
    if structured:
        condition = any(
            reuse_mode(rule) == "required" and count["purchase"]
            for rule, count in zip(rules, counts, strict=True)
        )
        topup = any(
            wanted and count["purchase"] > topup_allowance(rule, count["quantity"])
            for wanted, rule, count in zip(wants_reuse, rules, counts, strict=True)
        )
    else:
        shortage = sum(count["purchase"] for count in counts)
        condition = reuse_mode(state) == "required" and shortage > 0
        topup = any(wants_reuse) and shortage > topup_allowance(
            state, sum(line.quantity for line in draft_lines)
        )
    return department, lines, counts, condition, topup


def topup_allowance(rule, quantity):
    if rule.get("topup") == "fill":
        return quantity
    return (rule.get("topup_limit") or 0) if rule.get("topup") == "fixed" else 0


async def quote_draft(service, subject, state, access):
    await service.require(subject, "approval.create")
    draft, department, lines, result = await plan(service, subject, state)
    if result["status"] != "ready":
        if state.get(RESTORED) and result["status"] == "topup_required":
            # Preserve the historical restored shortfall response.
            return {key: result[key] for key in ("status", "lines")}
        return result
    catalog = await supplier.catalog(access.client, access.base_url, access.bearer)
    items = {item.item_id: item for item in catalog}
    if not {line.item_id for line in draft.lines} <= items.keys():
        raise ApprovalError(422, "procurement_item_unknown")
    total = 0
    for line, count in zip(lines, result["lines"], strict=True):
        if count["purchase"]:
            quote = await supplier.quote(
                access.client, access.base_url, access.bearer, line["item_id"], count["purchase"]
            )
            if quote.tenant != subject.tenant:
                raise ApprovalError(403, "procurement_quote_tenant_mismatch")
            if (
                quote.item_id != line["item_id"]
                or quote.quantity != count["purchase"]
                or quote.currency != items[line["item_id"]].currency
            ):
                raise ApprovalError(409, "procurement_quote_binding_mismatch")
            total += quote.total_cents
            line["quote"] = quote.quote
    await check_preconditions(service, subject, state, total=total)
    cap = state.get("budget_cents")
    result.update(total_cents=total, budget_cents=cap)
    if cap is not None and total > cap:
        return {
            **result,
            "status": "over_budget",
            "reason": REASONS["over_budget"],
            "excess_cents": total - cap,
        }
    return {
        **result,
        "request": {
            "business_type": "procurement",
            "text": "采购助手明确方案",
            "purpose": draft.purpose,
            "department_id": department,
            "lines": lines,
            "expected_total_cents": total,
            **({"exception_reason": draft.exception_reason} if draft.exception_reason else {}),
        },
    }


async def require_matching(service, subject, sid, state, request, correction_id=None):
    """The proposal, confirmation and submission cannot substitute a caller's allocation."""
    require_resolved(state)
    from core.assistant.procurement_conversation import proposal_preconditions

    proposal_preconditions(state)
    if request.get("onboarding_person_ids"):
        if state.get(RESTORED):
            raise ApprovalError(409, "assistant_procurement_onboarding_batch_required")
        from core.assistant.onboarding_batches import membership

        async with service.connection() as conn:
            batch = await membership(conn, sid)
        if batch and str(batch["demand_session_id"]) == sid:
            return  # The original adapter validates the persisted batch and members.
        raise ApprovalError(409, "assistant_procurement_onboarding_batch_required")
    managed = bool(
        state.get(RESTORED) or state.get("intent") or "draft" in state or "lines" in state
    )
    revision = request.get("revision_of")
    if revision or correction_id:
        saved_revision = state.get("draft", {}).get("revision_of")
        if not managed or (saved_revision and saved_revision == revision):
            return  # The original adapter authorizes the predecessor and successor.
        raise ApprovalError(409, "assistant_procurement_draft_requirement_changed")
    if not managed:
        lines = request.get("lines")
        # Legacy D2 single-seat requests can use the original adapter's self default.
        if (
            isinstance(lines, list)
            and len(lines) == 1
            and isinstance(line := lines[0], dict)
            and line.get("quantity") == 1
            and line.get("quote")
            and not (line.get("assignee_ids") or request.get("assignee_ids"))
        ):
            return
        if isinstance(lines, list) and any(
            isinstance(line, dict)
            and isinstance(line.get("quantity"), int)
            and isinstance(
                ids := line.get("assignee_ids") or request.get("assignee_ids") or [], list
            )
            and len(set(p for p in ids if isinstance(p, str))) != line["quantity"]
            for line in lines
        ):
            raise ApprovalError(409, "assistant_procurement_assignees_pending")
        return
    draft, department, expected, result = await plan(service, subject, state)
    if result["status"] != "ready":
        raise ApprovalError(409, "assistant_procurement_" + result["status"])
    actual = [
        {
            key: line[key]
            for key in ("item_id", "quantity", "assignee_ids", "reuse_allocations")
            if key in line and line[key] is not None
        }
        for line in request.get("lines", [])
    ]
    if (
        actual != expected
        or request.get("department_id") != department
        or request.get("purpose") != draft.purpose
        or request.get("revision_of")
        or request.get("assignee_ids")
        or any(line.get("reuse_order_id") for line in request["lines"])
    ):
        raise ApprovalError(409, "assistant_procurement_draft_or_inventory_changed")


def require_budget(state, total):
    cap = state.get("budget_cents")
    if cap is not None and total > cap:
        raise ApprovalError(409, "assistant_procurement_over_budget")
