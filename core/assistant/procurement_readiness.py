"""Pure eligibility for a draft with trusted, row-local allocations and verified assignees."""

REASONS = {
    "condition_not_met": "现有许可或金额不满足你设的采购条件。",
    "topup_required": "可复用席位不足，补买数量尚未获得授权。",
    "single_unassigned_unsupported": "单席空名单会按本人办理，请明确使用人。",
    "assignees_pending": "请先补齐使用人名单。",
    "purpose_pending": "请先说明采购用途。",
    "over_budget": "正式报价超过采购预算。",
}


def line_eligibility(*, quantity, verified_assignees, reuse, deferred):
    """Reuse never consumes an unnamed seat or an assignee from another row."""
    assigned = len(set(verified_assignees))
    pending = quantity - assigned
    status, reason = "ready", None
    if quantity == 1 and not assigned:
        status = "single_unassigned_unsupported"
    elif assigned < (reuse if deferred else quantity):
        status = "assignees_pending"
        if deferred:
            reason = f"本行复用 {reuse} 席，实名使用人还差 {reuse - assigned} 位。"
        else:
            reason = f"本行还需指定 {pending} 位使用人。"
    return {
        "assigned": assigned,
        "pending": pending,
        "status": status,
        "reason": reason or REASONS.get(status),
    }


def readiness(counts, lines, *, deferred, purpose, condition_not_met, topup_required):
    assignment_lines = [
        {
            "item_id": count["item_id"],
            "quantity": count["quantity"],
            **line_eligibility(
                quantity=count["quantity"],
                verified_assignees=line["assignee_ids"],
                reuse=count["reuse"],
                deferred=deferred,
            ),
        }
        for count, line in zip(counts, lines, strict=True)
    ]
    if condition_not_met:
        status = "condition_not_met"
    elif topup_required:
        status = "topup_required"
    elif not purpose.strip():
        status = "purpose_pending"
    else:
        blocked = next((line for line in assignment_lines if line["status"] != "ready"), None)
        status = blocked["status"] if blocked else "ready"
        reason = f"{blocked['item_id']}：{blocked['reason']}" if blocked else None
        return {"status": status, "reason": reason, "assignment_lines": assignment_lines}
    return {"status": status, "reason": REASONS[status], "assignment_lines": assignment_lines}
