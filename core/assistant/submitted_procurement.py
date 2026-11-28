"""Read-only responses to employee turns about submitted purchases."""

import re

from core.assistant.procurement_goal import NUMBER, number
from core.errors import ApprovalError
from core.procurement.manual_closure import require_open
from core.procurement.operations import authorize_parent, revision_target_eligibility
from core.procurement.revisions import payment_proof

BLOCKED = {
    "reconciliation_already_closed": "原采购已人工结案，不能继续修订。请查看结案记录。",
    "procurement_revision_already_replaced": "原申请已被后续修订替代，请查看后继申请。",
    "procurement_parent_required": "此申请不属于可单独修订的采购申请。",
    "procurement_revision_standalone_required": "此申请不属于可单独修订的采购申请。",
    "procurement_revision_requester_required": "只有原申请人可以修订采购申请。",
    "procurement_existing_effects_require_original_reconciliation": (
        "原申请有未核实的执行结果，请先核对原申请。"
    ),
    "procurement_order_receipt_unproven": "原申请的订单回执尚未核实，暂不能修订。",
    "procurement_retained_effect_changed": "原申请的已付款效果发生变化，请先核对原申请。",
    "procurement_revision_source_invalid": "原申请的执行计划已失效，暂不能修订。",
}

REVISION = re.compile(
    rf"(?:请)?(?:把|将)?(?:原申请|原单)?\s*(?:从?\s*(?:{NUMBER})\s*席(?:位)?)?"
    rf"\s*(?:改成|改为|调整为)\s*({NUMBER})\s*席(?:位)?[。！!]?"
)
SEPARATE = re.compile(rf"(?:请)?另外申请\s*({NUMBER})\s*席(?:位)?[。！!]?")


def request_items(context):
    return {
        line["item_id"]
        for group in ("quotes", "reused_licenses")
        for line in context.get(group, [])
    }


async def followup(conn, service, subject, submissions, text):
    refs = {s["request_ref"]["id"] for s in submissions}
    if revision := REVISION.fullmatch(text.strip()):
        return await revision_draft(conn, service, subject, refs, number(revision[1]))
    if separate := SEPARATE.fullmatch(text.strip()):
        quantity = number(separate[1])
        if not 1 <= quantity <= 10:
            return {"separate_blocked": "请明确另外申请的数量（1 至 10 席）。"}
        items = set()
        for rid in refs:
            row = await service.row(conn, rid, subject)
            await service.readable(row, subject, conn=conn)
            request_product_ids = request_items(row["snapshot"].get("procurement") or {})
            if not request_product_ids:
                return {"separate_blocked": "请明确另外申请的商品。"}
            items.update(request_product_ids)
        if len(items) == 1:
            return {"separate_demand": {"item_id": items.pop(), "quantity": quantity}}
        return {"separate_blocked": "请明确另外申请的商品。"}
    return None


async def revision_draft(conn, service, subject, refs, quantity):
    if len(refs) != 1:
        choices = "、".join(sorted(refs))
        replacements = await (
            await conn.execute(
                "SELECT parent_request_id,request_id FROM procurement_revisions "
                "WHERE tenant=%s AND parent_request_id=ANY(%s) AND request_id=ANY(%s) "
                "AND reason='requester_confirmed_new_quote_and_plan' ORDER BY parent_request_id",
                (subject.tenant, sorted(refs), sorted(refs)),
            )
        ).fetchall()
        history = "".join(
            f"{r['parent_request_id']} 已被 {r['request_id']} 替代。" for r in replacements
        )
        return {"revision_blocked": f"{history}请到工作台按编号选择要修订的申请：{choices}。"}
    parent_id = next(iter(refs))
    parent = await service.row(conn, parent_id, subject)
    try:
        await authorize_parent(service, conn, parent, subject, "revise")
        await require_open(conn, subject.tenant, parent["id"])
        context = parent["snapshot"]["procurement"]
        items = request_items(context) | {
            order["item_id"] for order in (context.get("source_revision") or {}).get("orders", [])
        }
        targets = [(next(iter(items)), quantity)] if len(items) == 1 else []
        _, evidence = await revision_target_eligibility(conn, service, parent, targets)
    except ApprovalError as error:
        if error.detail == "procurement_revision_target_exceeds_paid_license":
            return {"revision_blocked": f"目标 {quantity} 席超过原单已付许可数量，不能按原单修订。"}
        if error.detail not in BLOCKED:
            raise
        return {"revision_blocked": BLOCKED[error.detail]}
    if not 1 <= quantity <= 10 or len(items) != 1:
        return {"revision_blocked": "请明确要修订的商品和 1 至 10 席之间的目标总数。"}
    return {
        "revision_draft": {
            "parent_id": parent_id,
            "payment_proof": payment_proof(parent, evidence),
            "item_id": items.pop(),
            "purpose": context["purpose"],
            "target_quantity": quantity,
        }
    }
