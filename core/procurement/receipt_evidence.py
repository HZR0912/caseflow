"""Validate each journaled step against its supplier receipt and current resource."""

from collections import Counter
from dataclasses import dataclass, field

from core.errors import ApprovalError
from core.graph.contracts import Ref
from core.procurement.seat_capacity import refund_state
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


async def checked_effect(
    conn, row, step, entry, outputs, check, *, evidence=None, historical=False
):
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
    if historical:
        return historical_effect(row, step.operation, value, entry["key"], include_value=True)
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
            or refund_state(value).blocked
            or refund_state(value).refunded_count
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


async def seat_readback(conn, tenant, original, bind_key, *, allow_inactive=False):
    """Read the current seat and independently approved aftercare in one snapshot."""
    seat_id = original["id"]
    rows = await (
        await conn.execute(
            "SELECT s.state->'seats'->%s AS seat,COALESCE(v.version,0) AS revision, "
            "e.tenant,e.operation,e.receipt_key,e.request_id,e.changes,e.after_version, "
            "r.status_code,r.fingerprint,r.response, "
            "a.snapshot,a.plan_hash,a.requester,g.decision,g.contract, "
            "COALESCE(c.id,b.id)::text AS case_id, "
            "COALESCE(c.source_request_id,b.source_request_id) AS source_request_id, "
            "COALESCE(c.order_id,f.order_id) AS order_id, "
            "COALESCE(c.seat_id,f.seat_id) AS seat_id, "
            "COALESCE(c.requester,b.requester) AS buyer, f.id AS claim_id "
            "FROM mockcorp_state s "
            "LEFT JOIN mockcorp_resource_versions v ON v.tenant=s.tenant "
            "AND v.collection='seats' AND v.resource_id=%s "
            "LEFT JOIN mockcorp_asset_effects e ON e.tenant=s.tenant AND e.resource_id=%s "
            "AND e.operation IN ('money.rebind_seat','money.unbind_seat') "
            "LEFT JOIN mockcorp_receipts r ON r.tenant=e.tenant AND r.key=e.receipt_key "
            "LEFT JOIN approval_requests a ON a.tenant=e.tenant AND a.id=e.request_id "
            "LEFT JOIN approval_gates g ON g.request_id=a.id AND g.tenant=a.tenant "
            "AND g.gate_id='access' "
            "LEFT JOIN procurement_seat_rebind_cases c ON c.tenant=a.tenant "
            "AND c.asset_request_id=a.id AND c.status='submitted' "
            "AND e.operation='money.rebind_seat' "
            "LEFT JOIN procurement_seat_refund_claims f ON f.tenant=e.tenant "
            "AND f.asset_request_id=e.request_id AND f.stop_receipt_key=e.receipt_key "
            "AND f.id::text=a.snapshot->'seat_aftercare'->>'claim_id' "
            "AND e.operation='money.unbind_seat' "
            "LEFT JOIN procurement_seat_refund_cases b ON b.id=f.case_id "
            "WHERE s.tenant=%s ORDER BY e.changes->0->'after_revision', e.receipt_key",
            (seat_id, seat_id, f"user_binding:{seat_id}", tenant),
        )
    ).fetchall()
    state = rows[0]["seat"] if rows else None
    if not state or (state.get("active") is not True and not allow_inactive):
        raise ApprovalError(409, CHANGED)
    revision = rows[0]["revision"]
    # A unique original bind creates the resource at revision 1.
    before, previous_revision = original, 1
    for effect in rows:
        if effect["after_version"] is None:
            continue
        before, previous_revision = aftercare_after(effect, before, previous_revision, bind_key)
    if state != before or revision != previous_revision:
        raise ApprovalError(409, CHANGED)
    return state, revision


def aftercare_after(effect, before, previous_revision, bind_key):
    operation = effect["operation"]
    stopped = operation == "money.unbind_seat"
    seat_id = before["id"]
    changes = effect["changes"]
    response = effect["response"] or {}
    snapshot = effect["snapshot"] or {}
    decision = effect["decision"] or {}
    contract = effect["contract"] or {}
    case = snapshot.get("seat_aftercare") or {}
    selection = case.get("selection") or {}
    from core.assets.operations import ASSET_SCHEMAS
    from core.graph.contracts import PlanStep
    from core.tools.execution import idempotency_key

    steps = (snapshot.get("plan") or {}).get("steps") or []
    if len(steps) != 1:
        raise ApprovalError(409, CHANGED)
    try:
        step = PlanStep.model_validate(steps[0])
        payload = ASSET_SCHEMAS[operation].model_validate(step.arguments).model_dump(mode="json")
    except (KeyError, ValueError) as exc:
        raise ApprovalError(409, CHANGED) from exc
    expected_key = idempotency_key(
        effect["tenant"], effect["request_id"], effect["plan_hash"], step, step.arguments
    )
    if (
        effect["status_code"] != 200
        or response.get("operation") != operation
        or response.get("dry_run") is not False
        or response.get("diff") != changes
        or response.get("result") != {"id": seat_id, "version": effect["after_version"]}
        or digest(changes) != effect["after_version"]
        or snapshot.get("asset_mode") != "asset_operations_v1"
        or digest(snapshot) != effect["plan_hash"]
        or step.operation != operation
        or payload["resource_id"] != f"user_binding:{seat_id}"
        or effect["fingerprint"] != digest({"operation": operation, "payload": payload})
        or effect["receipt_key"] != expected_key
        or case.get("case_id") != effect["case_id"]
        or (
            stopped
            and (
                case.get("kind") != "refund_stop"
                or effect["claim_id"] is None
                or case.get("claim_id") != effect["claim_id"]
            )
        )
        or case.get("handler") != effect["requester"]
        or selection.get("request_id") != effect["source_request_id"]
        or selection.get("requester") != effect["buyer"]
        or selection.get("order_id") != effect["order_id"]
        or selection.get("seat_id") != effect["seat_id"]
        or decision.get("decision") != "approve"
        or decision.get("plan_hash") != effect["plan_hash"]
        or decision.get("gate_id") != "access"
        or not decision.get("actor")
        or decision["actor"] in {effect["requester"], selection.get("requester")}
        or not (
            ({"team_lead.approve", "finance.approve"} if stopped else {"finance.approve"})
            & set(contract.get("required_capabilities", []))
        )
        or selection.get("delivery_receipt_key") != bind_key
        or selection.get("seat_id") != seat_id
        or selection.get("order_id") != before["order_id"]
        or selection.get("item_id") != before["item"]
        or not isinstance(changes, list)
        or len(changes) != 1
        or not isinstance(changes[0], dict)
    ):
        raise ApprovalError(409, CHANGED)
    change = changes[0]
    after = change.get("after")
    after_revision = change.get("after_revision")
    user_id = after.get("user_id") if isinstance(after, dict) else None
    valid_after = (
        after == dict(before, active=False)
        if stopped
        else isinstance(user_id, str)
        and bool(user_id)
        and user_id != before["user_id"]
        and after == dict(before, user_id=user_id)
    )
    if (
        change.get("collection") != "seats"
        or change.get("id") != seat_id
        or change.get("before") != before
        or before.get("active") is not True
        or not valid_after
        or type(after_revision) is not int
        or after_revision != previous_revision + 1
        or step.arguments.get("expected_version") != digest([previous_revision, before])
    ):
        raise ApprovalError(409, CHANGED)
    return after, after_revision


async def current_effect(conn, row, operation, value, key, *, evidence=None):
    order = operation == "money.create_order"
    if not order:
        state, _ = await seat_readback(conn, row["tenant"], value, key, allow_inactive=True)
        if evidence is not None and evidence.seat != state:
            raise ApprovalError(409, CHANGED)
        return historical_effect(row, operation, value, key)
    current = await (
        await conn.execute(
            "SELECT state->'orders'->%s AS value FROM mockcorp_state WHERE tenant=%s",
            (value["id"], row["tenant"]),
        )
    ).fetchone()
    state = (current or {}).get("value") or {}
    fields = ("id", "item", "total_cents", "quantity", "currency")
    if any(state.get(k) != value[k] for k in fields) or refund_state(state).blocked:
        raise ApprovalError(409, CHANGED)
    return historical_effect(row, operation, value, key)


def historical_effect(row, operation, value, key, *, include_value=False):
    common = dict(item_id=value["item"], receipt_key=key, source_id=row["id"])
    if include_value:
        common["value"] = value
    if operation == "money.create_order":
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
    historical=False,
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
    reason = CHANGED if not historical and inherited != previous else None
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
                effect = await checked_effect(
                    conn, row, step, entry, outputs, check, historical=historical
                )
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
                if (
                    step.operation == "money.bind_seat"
                    and historical
                    and (value["order_id"], value["item"]) != binding_target(row, step, outputs)
                ):
                    raise ApprovalError(409, UNPROVEN)
                effect = (
                    historical_effect(row, step.operation, value, entry["key"], include_value=True)
                    if historical
                    else await current_effect(conn, row, step.operation, value, entry["key"])
                )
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
