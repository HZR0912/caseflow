"""Validate each journaled step against its supplier receipt and current resource."""

from collections import Counter

from core.errors import ApprovalError
from core.graph.contracts import Ref
from core.tools.preview_auth import digest

UNPROVEN = "procurement_order_receipt_unproven"
CONTRADICTION = "procurement_existing_effects_require_original_reconciliation"
CHANGED = "procurement_retained_effect_changed"
INVALID = "procurement_revision_source_invalid"


async def step_result(conn, row, step, entry, outputs, allocation):
    from apps.mockcorp.preview import SCHEMAS
    from core.tools.execution import idempotency_key

    succeeded = entry.get("status") == "succeeded"
    if entry.get("outcome_unknown") or entry.get("status") == "running":
        raise ApprovalError(409, CONTRADICTION)
    if not succeeded and entry.get("key"):
        committed = await (
            await conn.execute(
                "SELECT 1 FROM mockcorp_receipts WHERE tenant=%s AND key=%s AND status_code=201",
                (row["tenant"], entry["key"]),
            )
        ).fetchone()
        if committed:
            raise ApprovalError(409, CONTRADICTION)
    if any(isinstance(v, Ref) and v.step not in outputs for v in step.arguments.values()):
        if not succeeded and (not allocation or not (entry.get("attempts") or entry.get("key"))):
            return None
        raise ApprovalError(409, UNPROVEN)
    args = (
        SCHEMAS[step.operation]
        .model_validate(
            {
                k: outputs[v.step][v.field] if isinstance(v, Ref) else v
                for k, v in step.arguments.items()
            }
        )
        .model_dump(mode="json")
    )
    key = idempotency_key(row["tenant"], row["id"], row["plan_hash"], step, args)
    receipt = await (
        await conn.execute(
            "SELECT fingerprint,status_code,response FROM mockcorp_receipts "
            "WHERE tenant=%s AND key=%s",
            (row["tenant"], key),
        )
    ).fetchone()
    if not succeeded:
        if receipt and receipt["status_code"] == 201:
            raise ApprovalError(409, CONTRADICTION)
        if allocation and (
            row["status"] == "succeeded"
            or ((entry.get("attempts") or entry.get("key")) and entry.get("key") != key)
        ):
            raise ApprovalError(409, UNPROVEN)
        return None
    response = (receipt or {}).get("response")
    value = response.get("result") if isinstance(response, dict) else None
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("id"), str)
        or receipt["status_code"] != 201
        or entry.get("operation") != step.operation
        or entry.get("key") != key
        or receipt["fingerprint"] != digest({"operation": step.operation, "payload": args})
        or response.get("operation") != step.operation
        or response.get("dry_run") is not False
        or {"id": value["id"]} != entry.get("result")
    ):
        raise ApprovalError(409, UNPROVEN)
    if step.operation == "money.create_order":
        expected_currency = (
            args.get("currency") or row["snapshot"].get("procurement", {}).get("currency") or "CNY"
        )
        if (
            value.get("item") != args["item"]
            or value.get("quantity") != args["quantity"]
            or value.get("refunded_cents")
            or value.get("currency") != expected_currency
            or value.get("total_cents") != args["quantity"] * args["unit_price_cents"]
        ):
            raise ApprovalError(409, UNPROVEN)
    if step.operation == "money.bind_seat" and (
        value.get("order_id") != args["order_id"]
        or value.get("user_id") != args["user_id"]
        or not value.get("item")
        or value.get("active") is not True
    ):
        raise ApprovalError(409, UNPROVEN)
    return value


async def current_effect(conn, row, operation, value, key):
    order = operation == "money.create_order"
    current = await (
        await conn.execute(
            "SELECT state->%s->%s AS value FROM mockcorp_state WHERE tenant=%s",
            ("orders" if order else "seats", value["id"], row["tenant"]),
        )
    ).fetchone()
    state = (current or {}).get("value") or {}
    fields = (
        ("id", "item", "total_cents", "quantity", "currency")
        if order
        else ("id", "item", "order_id", "user_id", "active")
    )
    if any(state.get(k) != value[k] for k in fields) or (order and state.get("refunded_cents")):
        raise ApprovalError(409, CHANGED)
    common = dict(item_id=value["item"], receipt_key=key, source_id=row["id"])
    if order:
        return dict(
            **common,
            order_id=value["id"],
            total_cents=value["total_cents"],
            quantity=value["quantity"],
        )
    return dict(
        **common, seat_id=value["id"], order_id=value["order_id"], identity_user_id=value["user_id"]
    )


async def inspect_effects(conn, service, row, previous=None, *, allocation=False):
    """Fold locally proven steps onto verified predecessor evidence, reporting any uncertainty.

    A read may display independent successes. No write may use the proof if there is a reason.
    """
    from core.procurement.operations import execution_steps

    if digest(row["snapshot"]) != row["plan_hash"]:
        raise ApprovalError(409, INVALID)
    plan = service.cipher.open(row["execution_payload"], row["tenant"], row["id"])
    if digest(plan.model_dump(mode="json", exclude_unset=True)) != row["snapshot"].get(
        "execution_plan_hash"
    ):
        raise ApprovalError(409, INVALID)
    inherited = row["snapshot"]["procurement"].get("source_revision")
    reason = CHANGED if inherited != previous else None
    orders = {o["order_id"]: o for o in (previous or {}).get("orders", [])}
    seats = {s["seat_id"]: s for s in (previous or {}).get("seats", [])}
    saved = await execution_steps(conn, row)
    entries = {e["step_id"]: e for e in saved}
    counts = Counter(e["step_id"] for e in saved)
    if any(e.get("outcome_unknown") or e.get("status") == "running" for e in saved):
        reason = CONTRADICTION
    if allocation and entries.keys() - {step.id for step in plan.steps}:
        reason = reason or UNPROVEN
    outputs = {}
    for step in plan.ordered_steps():
        entry = entries.get(step.id, {})
        try:
            if allocation and counts[step.id] > 1:
                raise ApprovalError(409, UNPROVEN)
            value = await step_result(conn, row, step, entry, outputs, allocation)
            if value is None:
                continue
            if step.operation in {"money.create_order", "money.bind_seat"}:
                effect = await current_effect(conn, row, step.operation, value, entry["key"])
                (orders if step.operation == "money.create_order" else seats)[value["id"]] = effect
            outputs[step.id] = entry["result"]
        except ApprovalError as exc:
            if exc.status != 409:
                raise
            reason = reason or exc.detail
    proof = dict(
        parent_id=row["id"],
        parent_plan_hash=row["plan_hash"],
        paid_cents=sum(o["total_cents"] for o in orders.values()),
        orders=sorted(orders.values(), key=lambda o: o["order_id"]),
        seats=sorted(seats.values(), key=lambda s: s["seat_id"]),
    )
    return proof, reason
