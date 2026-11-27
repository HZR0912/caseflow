"""Validate each journaled step against its supplier receipt and current resource."""

from collections import Counter
from dataclasses import dataclass, field

from core.errors import ApprovalError
from core.graph.contracts import Ref
from core.tools.preview_auth import digest

UNPROVEN = "procurement_order_receipt_unproven"
CONTRADICTION = "procurement_existing_effects_require_original_reconciliation"
CHANGED = "procurement_retained_effect_changed"
INVALID = "procurement_revision_source_invalid"


VERIFIED_DELIVERED = "verified_delivered"
VERIFIED_NOT_COMMITTED = "verified_not_committed"


def ambiguous(entry):
    return entry.get("outcome_unknown") or entry.get("status") == "running"


@dataclass
class AllocationEvidence:
    settled: set[str] = field(default_factory=set)
    pending_bindings: list = field(default_factory=list)
    anomalies: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class SeatEvidence:
    """Inputs for a check captured by the same statement that counts occupied seats."""

    receipt: dict | None
    seat: dict | None
    active_receipt_fingerprints: list[list[str]]


# One fingerprint list per active seat, including empty lists for receiptless seats.
# Both the settlement check and the capacity fold read this evidence with the stock.
ACTIVE_BINDING_RECEIPTS = (
    "ARRAY(SELECT to_jsonb(ARRAY(SELECT r.fingerprint FROM mockcorp_receipts r "
    "WHERE r.tenant=target.tenant AND r.key<>target.key AND r.status_code=201 "
    "AND r.response->>'operation'='money.bind_seat' AND r.response->'dry_run'='false' "
    "AND r.response->'result'->>'id'=active.key "
    "AND r.response->'result'->>'order_id'=target.order_id "
    "AND r.response->'result'->>'user_id'=target.user_id "
    "AND r.response->'result'->>'item'=active.value->>'item' "
    "AND r.response->'result'->'active'='true')) "
    "FROM jsonb_each(target.seats) active WHERE active.value->>'order_id'=target.order_id "
    "AND active.value->>'user_id'=target.user_id AND active.value->'active'='true')"
)


def resolved_id(value, outputs):
    if isinstance(value, Ref):
        value = (outputs.get(value.step) or {}).get(value.field)
    return value if isinstance(value, str) and value else None


def quote_items(context):
    return (
        (quote.get("step_id", f"order_{index}"), quote["item_id"])
        for index, quote in enumerate(context.get("quotes", []), 1)
    )


def binding_target(row, step, outputs):
    context = row["snapshot"]["procurement"]
    ref = step.arguments.get("order_id")
    order_id = resolved_id(ref, outputs)
    if not order_id or context.get("allocation_order_id") not in (None, order_id):
        raise ApprovalError(409, UNPROVEN)
    if isinstance(ref, Ref):
        items = {item_id for step_id, item_id in quote_items(context) if step_id == ref.step}
    else:
        items = {
            r["item_id"] for r in context.get("reused_licenses", []) if r["order_id"] == order_id
        }
    if len(items) != 1:
        raise ApprovalError(409, UNPROVEN)
    return order_id, next(iter(items))


def projected_binding(step, outputs):
    arguments = dict(step.arguments)
    order_id = resolved_id(arguments.get("order_id"), outputs)
    if order_id:
        arguments["order_id"] = order_id
    return step.model_copy(update={"arguments": arguments})


async def allocation_checks(conn, row):
    if not row["snapshot"].get("procurement"):
        return {}
    events = await (
        await conn.execute(
            "SELECT e.event_key,e.step_id,e.status,e.summary, "
            "(g.revoked_at IS NOT NULL AND g.contract->'steps' ? e.step_id) AS fenced "
            "FROM workflow_events e LEFT JOIN approval_gates g "
            "ON g.request_id=e.request_id AND g.gate_id=e.gate_id "
            "WHERE e.tenant=%s AND e.request_id=%s AND e.event_key LIKE 'allocation_check:%%'",
            (row["tenant"], row["id"]),
        )
    ).fetchall()
    return {e["step_id"]: e for e in events if e["event_key"] == f"allocation_check:{e['step_id']}"}


async def checked_effect(conn, row, step, entry, outputs, check, *, evidence=None):
    """A check is a historical fact, not a substitute for current supplier evidence."""
    from core.graph.stages import TERMINAL

    summary = check["summary"]
    order_id, item_id = binding_target(row, step, outputs)
    if (
        step.operation != "money.bind_seat"
        or not ambiguous(entry)
        or not entry.get("key")
        or check["step_id"] != step.id
        or summary.get("receipt_key") != entry["key"]
        or summary.get("step_id") != step.id
        or summary.get("order_id") != order_id
        or summary.get("item_id") != item_id
    ):
        raise ApprovalError(409, UNPROVEN)
    if check["status"] == VERIFIED_NOT_COMMITTED:
        if not check["fenced"] or row["status"] not in TERMINAL:
            raise ApprovalError(409, CONTRADICTION)
        await step_result(
            conn, row, step, entry, outputs, True, pending=True, missing=True, evidence=evidence
        )
        return None
    if check["status"] != VERIFIED_DELIVERED:
        raise ApprovalError(409, UNPROVEN)
    value = await step_result(
        conn, row, step, entry, outputs, True, pending=True, evidence=evidence
    )
    if value is None or value["id"] != summary.get("seat_id") or value["item"] != item_id:
        raise ApprovalError(409, UNPROVEN)
    return await current_effect(conn, row, step.operation, value, entry["key"], evidence=evidence)


async def active_binding_receipts(conn, tenant, args, key):
    row = await (
        await conn.execute(
            f"SELECT {ACTIVE_BINDING_RECEIPTS} AS fingerprints "
            "FROM (SELECT tenant,state->'seats' AS seats,%s::text AS order_id,"
            "%s::text AS user_id,%s::text AS key FROM mockcorp_state WHERE tenant=%s) target",
            (args["order_id"], args["user_id"], key, tenant),
        )
    ).fetchone()
    return row["fingerprints"] if row else []


async def step_result(
    conn, row, step, entry, outputs, allocation, *, pending=False, missing=False, evidence=None
):
    from apps.mockcorp.preview import SCHEMAS
    from core.tools.execution import idempotency_key

    succeeded = entry.get("status") == "succeeded"
    if not pending and ambiguous(entry):
        raise ApprovalError(409, CONTRADICTION)
    if not pending and not succeeded and entry.get("key"):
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
    receipt = (
        evidence.receipt
        if evidence is not None
        else await (
            await conn.execute(
                "SELECT fingerprint,status_code,response FROM mockcorp_receipts "
                "WHERE tenant=%s AND key=%s",
                (row["tenant"], key),
            )
        ).fetchone()
    )
    if pending:
        if entry.get("operation") != step.operation or entry.get("key") != key:
            raise ApprovalError(409, UNPROVEN)
        if missing:
            if receipt and receipt["status_code"] == 201:
                raise ApprovalError(409, CONTRADICTION)
            if step.operation == "money.bind_seat":
                fingerprints = (
                    evidence.active_receipt_fingerprints
                    if evidence is not None
                    else await active_binding_receipts(conn, row["tenant"], args, key)
                )
                expected = digest({"operation": step.operation, "payload": args})
                if any(expected not in candidates for candidates in fingerprints):
                    raise ApprovalError(409, CONTRADICTION)
            if entry.get("result"):
                raise ApprovalError(409, UNPROVEN)
            return None
        if not receipt and not entry.get("result"):
            return None
    elif not succeeded:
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
        or ((not pending or entry.get("result")) and {"id": value["id"]} != entry.get("result"))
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


async def current_effect(conn, row, operation, value, key, *, evidence=None):
    order = operation == "money.create_order"
    if evidence is None:
        current = await (
            await conn.execute(
                "SELECT state->%s->%s AS value FROM mockcorp_state WHERE tenant=%s",
                ("orders" if order else "seats", value["id"], row["tenant"]),
            )
        ).fetchone()
        state = (current or {}).get("value") or {}
    else:
        state = evidence.seat or {}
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


async def inspect_effects(
    conn,
    service,
    row,
    previous=None,
    *,
    allocation=False,
    evidence: AllocationEvidence | None = None,
    collect_pending=True,
):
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
    issues = evidence.anomalies if evidence is not None else set()
    if reason:
        issues.add(reason)
    orders = {o["order_id"]: o for o in (previous or {}).get("orders", [])}
    seats = {s["seat_id"]: s for s in (previous or {}).get("seats", [])}
    saved = await execution_steps(conn, row)
    entries = {e["step_id"]: e for e in saved}
    counts = Counter(e["step_id"] for e in saved)
    checks = await allocation_checks(conn, row)
    if allocation and entries.keys() - {step.id for step in plan.steps}:
        reason = reason or UNPROVEN
        issues.add(UNPROVEN)
    outputs = {}
    for step in plan.ordered_steps():
        entry = entries.get(step.id, {})
        check = checks.get(step.id)
        unknown_bind = (
            evidence is not None
            and collect_pending
            and step.operation == "money.bind_seat"
            and not row["snapshot"].get("onboarding_p5")
            and ambiguous(entry)
        )
        if ambiguous(entry) and not check:
            reason = CONTRADICTION
            if not unknown_bind:
                issues.add(CONTRADICTION)
        try:
            if allocation and counts[step.id] > 1:
                raise ApprovalError(409, UNPROVEN)
            if check:
                effect = await checked_effect(conn, row, step, entry, outputs, check)
                if effect:
                    seats[effect["seat_id"]] = effect
                    outputs[step.id] = {"id": effect["seat_id"]}
                if evidence is not None:
                    evidence.settled.add(step.id)
                continue
            value = await step_result(
                conn, row, step, entry, outputs, allocation, pending=unknown_bind
            )
            if unknown_bind:
                evidence.pending_bindings.append((projected_binding(step, outputs), value))
                continue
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
            issues.add(exc.detail)
            if unknown_bind and counts[step.id] == 1:
                evidence.pending_bindings.append((projected_binding(step, outputs), None))
    proof = dict(
        parent_id=row["id"],
        parent_plan_hash=row["plan_hash"],
        paid_cents=sum(o["total_cents"] for o in orders.values()),
        orders=sorted(orders.values(), key=lambda o: o["order_id"]),
        seats=sorted(seats.values(), key=lambda s: s["seat_id"]),
    )
    return proof, reason
