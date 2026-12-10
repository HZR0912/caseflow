"""Refund planning and revalidation against the original payment receipt."""

from datetime import UTC, datetime, timedelta

from core.errors import ApprovalError
from core.graph.contracts import Plan, PlanStep
from core.graph.requests import RequestEnvelope
from core.procurement.intake import ProcurementContext
from core.procurement.policy import current_threshold
from pydantic import Field


class RefundRequest(RequestEnvelope):
    text: str = "采购退款"
    order_id: str = Field(min_length=1, max_length=100)
    amount_cents: int = Field(strict=True, gt=0)
    reason: str = Field(min_length=1, max_length=500)


async def original(conn, tenant, order_id):
    saved = await (
        await conn.execute(
            "SELECT s.state->'orders'->%s AS value, s.state->'seats' AS seats, "
            "r.key,r.response FROM mockcorp_state s JOIN mockcorp_receipts r "
            "ON r.tenant=s.tenant AND r.status_code=201 "
            "AND r.response->>'operation'='money.create_order' "
            "AND r.response->'result'->>'id'=%s WHERE s.tenant=%s",
            (order_id, order_id, tenant),
        )
    ).fetchone()
    if not saved or not saved["value"]:
        raise ApprovalError(409, "procurement_original_payment_receipt_required")
    return saved


def eligibility(saved, amount):
    order = saved["value"]
    if amount > order["total_cents"] - order["refunded_cents"]:
        raise ApprovalError(409, "refund_exceeds_payment")
    purchased = order.get("purchased_at")
    if not purchased or datetime.now(UTC) - datetime.fromisoformat(purchased) > timedelta(days=7):
        return "refund_window_or_history_requires_manual_review"
    if any(s["order_id"] == order["id"] for s in saved["seats"].values()):
        return "activated_proration_or_supplier_dispute_requires_manual_review"
    return None


async def verify(conn, row):
    proof = row["snapshot"]["procurement"]["refund"]
    saved = await original(conn, row["tenant"], proof["order_id"])
    if saved["key"] != proof["payment_receipt_key"]:
        raise ApprovalError(409, "procurement_original_payment_changed")
    if proof.get("policy") in {"seat_refund_b1", "seat_refund_b2"}:
        from core.procurement.seat_refund_reviews import verify_execution

        await verify_execution(conn, row, saved)
        return
    execution = await (
        await conn.execute("SELECT journal FROM execution_runs WHERE request_id=%s", (row["id"],))
    ).fetchone()
    for entry in (execution or {}).get("journal", {}).get("steps", []):
        if entry["operation"] == "money.refund" and entry["status"] == "succeeded":
            receipt = await (
                await conn.execute(
                    "SELECT response FROM mockcorp_receipts WHERE tenant=%s AND key=%s AND "
                    "status_code=201",
                    (row["tenant"], entry["key"]),
                )
            ).fetchone()
            result = (receipt or {}).get("response", {}).get("result", {})
            if (
                result.get("id") == entry["result"]["id"]
                and result.get("order_id") == proof["order_id"]
                and result.get("amount_cents") == proof["amount_cents"]
            ):
                return
            raise ApprovalError(409, "procurement_refund_receipt_unproven")
    reason = eligibility(saved, proof["amount_cents"])
    if reason:
        raise ApprovalError(409, reason)


async def prepare(
    conn, tenant, requester, department, body, saved, *, seat_proof=None, policy=None
):
    from core.graph.approval_service import digest
    from core.procurement.evidence import explain

    refund = {
        "order_id": body.order_id,
        "amount_cents": body.amount_cents,
        "payment_receipt_key": saved["key"],
        "policy": policy or "unopened_seven_days",
    }
    arguments = {"order_id": body.order_id, "amount_cents": body.amount_cents}
    if seat_proof is not None:
        if policy not in {"seat_refund_b1", "seat_refund_b2"}:
            raise ApprovalError(409, "seat_refund_proof_invalid")
        refund.update(proof=seat_proof, proof_digest=digest(seat_proof))
        arguments.update(case_id=seat_proof["case_id"], proof_digest=refund["proof_digest"])
        if policy == "seat_refund_b2":
            arguments["review_id"] = seat_proof["review_id"]

    threshold, version = await current_threshold(conn, tenant)
    context = ProcurementContext(
        department_id=department,
        requester_id=requester,
        purpose=body.reason,
        total_cents=body.amount_cents,
        threshold_cents=threshold,
        policy_version=version,
        high_amount=body.amount_cents >= threshold,
        quotes=[],
        refund=refund,
    )
    plan = Plan(
        steps=[
            PlanStep(
                id="refund_1",
                operation="money.refund",
                arguments=arguments,
                risk="high",
                reversibility="irreversible",
                rollback="退款须由独立财务批准；收据不明先按原键对账，不能再次扣款抵消。",
            )
        ]
    )
    snapshot = {
        "status": "awaiting_approval",
        "business_type": "procurement",
        "plan": plan.model_dump(mode="json"),
        "facts": context.model_dump(mode="json"),
        "procurement": context.model_dump(mode="json"),
        "evidence": explain(refund=True),
    }
    return snapshot, plan
