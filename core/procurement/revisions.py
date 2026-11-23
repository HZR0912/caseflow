"""Read-only receipt evidence retained by the existing atomic revision command."""

from core.errors import ApprovalError
from core.graph.contracts import Ref
from core.tools.preview_auth import digest


def approval_amount(context):
    return max(
        context.get("approval_total_cents") or 0,
        context["total_cents"] + (context.get("source_revision") or {}).get("paid_cents", 0),
    )


def payment_proof(parent, evidence):
    return digest({
        "parent": parent["id"], "plan": parent["plan_hash"], "orders": evidence["orders"],
    })


async def retained(conn, service, parent, *, depth=0):
    from apps.mockcorp.preview import SCHEMAS
    from core.procurement.operations import journal
    from core.tools.execution import idempotency_key

    if depth > 10 or digest(parent["snapshot"]) != parent["plan_hash"]:
        raise ApprovalError(409, "procurement_revision_source_invalid")
    context = parent["snapshot"]["procurement"]
    inherited = context.get("source_revision")
    orders, seats = {}, {}
    if inherited:
        original = await verify(conn, service, parent, depth=depth + 1)
        orders = {o["order_id"]: o for o in original["orders"]}
        seats = {s["seat_id"]: s for s in original["seats"]}
    plan = service.cipher.open(parent["execution_payload"], parent["tenant"], parent["id"])
    if digest(plan.model_dump(mode="json", exclude_unset=True)) != parent["snapshot"].get(
        "execution_plan_hash"
    ):
        raise ApprovalError(409, "procurement_revision_source_invalid")
    entries = {e["step_id"]: e for e in await journal(conn, parent)}
    outputs = {}
    for step in plan.ordered_steps():
        entry = entries.get(step.id, {})
        if entry.get("status") != "succeeded":
            continue
        if any(isinstance(v, Ref) and v.step not in outputs for v in step.arguments.values()):
            raise ApprovalError(409, "procurement_order_receipt_unproven")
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
        key = idempotency_key(parent["tenant"], parent["id"], parent["plan_hash"], step, args)
        receipt = await (
            await conn.execute(
                "SELECT fingerprint,status_code,response FROM mockcorp_receipts "
                "WHERE tenant=%s AND key=%s",
                (parent["tenant"], key),
            )
        ).fetchone()
        if (
            not receipt
            or receipt["status_code"] != 201
            or entry.get("key") != key
            or receipt["fingerprint"] != digest({"operation": step.operation, "payload": args})
            or receipt["response"].get("operation") != step.operation
            or receipt["response"].get("dry_run") is not False
            or {"id": receipt["response"].get("result", {}).get("id")} != entry.get("result")
        ):
            raise ApprovalError(409, "procurement_order_receipt_unproven")
        value = receipt["response"]["result"]
        outputs[step.id] = entry["result"]
        if step.operation == "money.create_order":
            orders[value["id"]] = dict(
                order_id=value["id"],
                item_id=value["item"],
                total_cents=value["total_cents"],
                quantity=value["quantity"],
                receipt_key=key,
                source_id=parent["id"],
            )
        elif step.operation == "money.bind_seat":
            seats[value["id"]] = dict(
                seat_id=value["id"],
                order_id=args["order_id"],
                identity_user_id=args["user_id"],
                item_id=value["item"],
                receipt_key=key,
                source_id=parent["id"],
            )
    for collection, rows, key in (
        ("orders", orders.values(), "order_id"),
        ("seats", seats.values(), "seat_id"),
    ):
        for item in rows:
            current = await (
                await conn.execute(
                    "SELECT state->%s->%s AS value FROM mockcorp_state WHERE tenant=%s",
                    (collection, item[key], parent["tenant"]),
                )
            ).fetchone()
            value = (current or {}).get("value") or {}
            if collection == "orders":
                valid = (
                    value.get("item") == item["item_id"]
                    and value.get("total_cents") == item["total_cents"]
                    and value.get("quantity") == item["quantity"]
                    and not value.get("refunded_cents")
                )
            else:
                valid = (
                    value.get("active")
                    and value.get("order_id") == item["order_id"]
                    and value.get("user_id") == item["identity_user_id"]
                    and value.get("item") == item["item_id"]
                )
            if not valid:
                raise ApprovalError(409, "procurement_retained_effect_changed")
    return dict(
        parent_id=parent["id"],
        parent_plan_hash=parent["plan_hash"],
        paid_cents=sum(o["total_cents"] for o in orders.values()),
        orders=sorted(orders.values(), key=lambda o: o["order_id"]),
        seats=sorted(seats.values(), key=lambda s: s["seat_id"]),
    )


async def verify(conn, service, row, *, depth=0):
    proof = row["snapshot"]["procurement"].get("source_revision")
    if not proof:
        return None
    parent = await (
        await conn.execute(
            "SELECT * FROM approval_requests WHERE tenant=%s AND id=%s",
            (row["tenant"], proof["parent_id"]),
        )
    ).fetchone()
    if (
        not parent
        or parent["requester"] != row["requester"]
        or parent["id"] == row["id"]
        or parent["plan_hash"] != proof["parent_plan_hash"]
    ):
        raise ApprovalError(409, "procurement_revision_source_invalid")
    actual = await retained(conn, service, parent, depth=depth)
    if proof != actual:
        raise ApprovalError(409, "procurement_retained_effect_changed")
    return actual
