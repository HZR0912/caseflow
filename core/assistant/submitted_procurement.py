"""Read-only responses to employee turns about submitted purchases."""

import re

from core.assistant.followup import progress
from core.assistant.procurement_goal import NUMBER, number
from core.errors import ApprovalError
from core.procurement.manual_closure import load_manual_closure, require_open
from core.procurement.operations import authorize_parent, revision_target_eligibility
from core.procurement.revisions import payment_proof
from core.rag.tokenizer import normalize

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
STATUS_QUESTION = re.compile(
    r"进[度展]|状态|原因|为什么|为何|怎么(?:还|没|样|卡住)|到哪(?:里|一步|个环节)|"
    r"卡在|卡哪|多久|何时|什么时候|(?:还没|有没有|是否|是不是).{0,6}"
    r"(?:提交|审批|批准|通过|完成|到账|交付|分配)|"
    r"(?:提交|审批|批准|通过|付款|完成|交付|分配)(?:了[吗没么]|好了吗|没有|了没有)"
)
REQUEST_ID = re.compile(
    r"(?<![A-Za-z0-9_-])[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}(?![A-Za-z0-9_-])",
    re.I,
)
UNVERIFIED = "无法核实指定的申请。请使用本会话中本人已提交且当前可查看的申请编号。"


async def readable_owned_request(conn, service, subject, rid):
    try:
        row = await service.row(conn, rid, subject)
        if row["requester"] == subject.id and row["snapshot"].get("procurement"):
            await service.readable(row, subject, conn=conn)
            return True
    except ApprovalError as exc:
        if exc.status not in {403, 404}:
            raise
    return False


async def delivery_progress(conn, tenant, delivery, state, label):
    expected = delivery.get("expected_seats", 0)
    if not expected or not (
        state in {"succeeded", "partial", "unassigned", "unknown", "manually_closed"}
        or delivery.get("delivered_seats")
        or delivery.get("unknown_steps")
        or delivery.get("pending_verification_seats")
    ):
        return label, None
    candidates = {
        (seat["receipt_key"], seat["seat_id"])
        for group in ("deliveries", "retained_seats")
        for seat in delivery.get(group, [])
        if seat.get("receipt_key") and seat.get("seat_id")
    }
    rows = (
        await (
            await conn.execute(
                "SELECT key, response->'result'->>'id' AS seat_id FROM mockcorp_receipts "
                "WHERE tenant=%s AND key=ANY(%s) AND status_code=201 "
                "AND response->>'operation'='money.bind_seat' AND response->>'dry_run'='false'",
                (tenant, sorted({key for key, _ in candidates})),
            )
        ).fetchall()
        if candidates
        else []
    )
    count = len({row["seat_id"] for row in rows if (row["key"], row["seat_id"]) in candidates})
    if count == expected:
        return label, f"逐项回执已核实 {count}/{expected} 席"
    if state in {"succeeded", "partial"}:
        label = "部分交付，剩余待核对" if count else "办理记录未能证实交付"
    if count:
        return label, f"逐项回执已核实 {count}/{expected} 席，另有 {expected - count} 席未核实交付"
    return label, "没有核实到逐项交付回执，不能确认已交付"


async def status_reply(conn, service, subject, refs, text):
    current = service.current_subject(subject.id, subject.tenant)
    if not current or not current.active or current != subject:
        return UNVERIFIED
    mentioned = {m[0].lower() for m in REQUEST_ID.finditer(text)}
    if mentioned and not mentioned <= refs:
        return UNVERIFIED
    candidates = mentioned or refs
    readable = [
        rid
        for rid in sorted(candidates)
        if await readable_owned_request(conn, service, current, rid)
    ]
    if not readable or (mentioned and len(readable) != len(mentioned)):
        return UNVERIFIED
    if len(candidates) > 1:
        return "本会话有多笔关联申请，请选择要查询的申请编号：" + "、".join(readable) + "。"

    rid = readable[0]
    try:
        record = await service.get(rid, current)
    except ApprovalError as exc:
        if exc.status in {403, 404}:
            return UNVERIFIED
        raise
    business = record.get("business") or (record.get("approval_view") or {}).get("business") or {}
    resolution = await (
        await conn.execute(
            "SELECT decision FROM reconciliation_resolutions WHERE request_id=%s", (rid,)
        )
    ).fetchone()
    closure = await load_manual_closure(conn, subject.tenant, rid)
    state, label = progress(record, business, bool(resolution or closure))
    label, delivery = await delivery_progress(
        conn, subject.tenant, business.get("delivery") or {}, state, label
    )
    reason = {
        "rejected": "审批未通过",
        "cancelled": "申请已撤回或取消",
        "expired": "审批期限已到",
        "superseded": "原申请已由后继流程替代",
    }.get(state)
    if state == "waiting_others":
        reason = (business.get("progress") or {}).get("next_action")
        if record.get("status") == "awaiting_approval":
            gate = (business.get("approval") or {}).get("semantics")
            if gate:
                reason = f"{reason or '当前待审批'}（{gate}）"
    return f"申请 {rid}：" + "；".join(part for part in (label, reason, delivery) if part) + "。"


def request_items(context):
    return {
        line["item_id"]
        for group in ("quotes", "reused_licenses")
        for line in context.get(group, [])
    }


async def followup(conn, service, subject, submissions, text):
    refs = {
        str(s["request_ref"]["id"]).lower()
        for s in submissions
        if s["request_ref"].get("kind") == "approval"
    }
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
    normalized = normalize(text)
    if STATUS_QUESTION.search(normalized):
        return {"procurement_reply": await status_reply(conn, service, subject, refs, normalized)}
    return {
        "procurement_reply": "原申请未变更。可查询进度，或通过原申请的修订入口调整；"
        "如需另买，请明确另外申请或新开采购会话。"
    }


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
