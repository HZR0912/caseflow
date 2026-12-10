"""Read-only D7 presentation of authorized, frozen business facts.

No new workflow state, inference from proposed assignees, or changes to signed plans.
Private conversation content is deliberately not an input to this projection.
"""

from core.procurement.revisions import approval_amount

TITLES = {
    "procurement": "独立采购",
    "onboarding": "入职资源",
    "onboarding_procurement": "入职与组合采购",
    "offboarding": "离职交接",
    "role_change": "转岗调权",
    "temporary_access": "临时授权（转岗调权）",
    "expiry": "到期回收",
    "refund": "退款",
    "unknown": "历史业务（类型待核实）",
}


def business_type(snapshot):
    procurement = snapshot.get("procurement") or {}
    if procurement.get("refund"):
        return "refund"
    if snapshot.get("onboarding_p5"):
        return "onboarding_procurement" if procurement else "onboarding"
    if procurement:
        return "procurement"
    lifecycle = snapshot.get("lifecycle") or {}
    if lifecycle:
        templates = lifecycle.get("role_change_templates") or {}
        if templates.get("temporary_access") or lifecycle.get("temporary_access"):
            return "temporary_access"
        return lifecycle.get("mode") if lifecycle.get("mode") in TITLES else "unknown"
    explicit = snapshot.get("business_type")
    if explicit:
        return explicit if explicit in TITLES else "unknown"
    # Old P2 onboarding has a typed employee roster; an empty unknown document does not.
    return "onboarding" if (snapshot.get("facts") or {}).get("employees") else "unknown"


def field(label, value, *, state=None):
    return dict(
        label=label,
        value=value,
        state=state or ("known" if value is not None and value != "" else "history_missing"),
        source="approved_snapshot",
    )


def checklist(kind, gate, *, correction=False):
    if kind == "refund":
        rows = ["原订单与付款收据", "可退款范围、退款金额与理由"]
    elif kind == "procurement":
        rows = ["商品、数量、用途与费用归属", "使用人、库存复用与未分配席位"]
    elif kind in {"onboarding", "onboarding_procurement"}:
        rows = ["已确认人员、岗位与生效日期", "岗位模板、资源范围与授权期限"]
        if kind == "onboarding_procurement":
            rows.append("整单采购与原许可交付依据")
    elif kind == "offboarding":
        rows = ["离职人员与生效时间", "接收人本人确认及保留、交接、回收范围"]
    elif kind in {"role_change", "temporary_access"}:
        rows = ["源与目标部门、岗位及本人接收确认", "保留、撤销、新增范围与授权到期时间"]
    elif kind == "expiry":
        rows = ["原授权与精确资源实例", "到期时间及唯一回收收据"]
    else:
        rows = ["历史类型和已批准版本需要核实，不能套用入职资料"]
    if gate == "finance" and kind in {"offboarding", "role_change", "temporary_access", "expiry"}:
        rows += ["原席位、使用人与本关解绑范围", "保留原订单和账务，解绑不等于退款"]
    elif gate == "finance":
        rows += ["付款或退款口径、原已付与本次应付", "当前规则版本、额度及独立签署资格"]
    elif gate in {"access", "security", "new_access", "identity"}:
        rows.append("本关实际授权对象、风险与撤销限制")
    else:
        rows.append("本关批准范围与业务必要性")
    if correction:
        rows.append("原申请效果保留，剩余范围须重新确认与审批")
    return rows


def project(record, *, payments=None):
    snapshot = record.get("snapshot") or {}
    kind = business_type(snapshot)
    procurement = snapshot.get("procurement") or {}
    facts = snapshot.get("facts") or {}
    onboarding = snapshot.get("onboarding_p5") or {}
    lifecycle = snapshot.get("lifecycle") or {}
    correction = bool(
        procurement.get("source_revision")
        or onboarding.get("continuation")
        or any(c.get("successor_id") == record.get("id") for c in record.get("corrections", []))
    )
    fields = []
    if procurement:
        refund = procurement.get("refund")
        if refund:
            fields += [
                field("原订单", refund.get("order_id")),
                field("原付款凭证", refund.get("payment_receipt_key")),
                field("退款用途", procurement.get("purpose")),
            ]
        else:
            items = [*procurement.get("quotes", []), *procurement.get("reused_licenses", [])]
            requested_people = list(
                dict.fromkeys(
                    [
                        *procurement.get("assignee_ids", []),
                        *[
                            a["person_id"]
                            for assignments in (procurement.get("assignments") or {}).values()
                            for a in assignments
                            if a.get("person_id")
                        ],
                    ]
                )
            )
            fields += [
                field(
                    "商品与数量",
                    "、".join(f"{q.get('name') or q['item_id']} × {q['quantity']}" for q in items),
                ),
                field("用途", procurement.get("purpose")),
                field("费用归属部门", procurement.get("department_id")),
                field(
                    "申请使用人",
                    "、".join(requested_people) or "本次未指定使用人",
                ),
            ]
    if kind in {"onboarding", "onboarding_procurement"}:
        fields += [
            field("岗位 / 团队", onboarding.get("job_role") or facts.get("role")),
            field(
                "办理人员",
                "、".join(r["person_id"] for r in onboarding.get("hr_records", []))
                or "、".join(e.get("name", "") for e in facts.get("employees", [])),
            ),
            field("入职日期", onboarding.get("effective_at") or facts.get("start_date")),
            field("权限截止", onboarding.get("access_expires_at") or facts.get("end_date")),
            field("代码仓库", facts.get("repo_id")),
            field("仓库权限", facts.get("permission")),
            field("邮箱域", facts.get("email_domain")),
        ]
    elif lifecycle:
        fields += [
            field("办理对象", lifecycle.get("subject_id")),
            field("生效时间", lifecycle.get("effective_at")),
        ]
        templates = lifecycle.get("role_change_templates") or {}
        for index, template in enumerate(templates.get("templates", [])):
            fields.append(
                field(
                    "源部门 / 岗位" if index == 0 else "目标部门 / 岗位",
                    f"{template.get('department_id')} / {template.get('job_role')}",
                )
            )
        if templates:
            fields.append(field("新增授权截止", templates.get("authorization_valid_until")))
    elif kind == "unknown":
        fields.append(field("业务类型", None, state="history_missing"))
    financials = None
    if procurement:
        retained = procurement.get("source_revision") or {}
        demand = procurement.get("source_demand") or {}
        prior_paid = demand.get("total_cents", retained.get("paid_cents", 0))
        financials = dict(
            currency="CNY",
            approval_cents=max(approval_amount(procurement), prior_paid),
            original_paid_cents=(
                payments["confirmed_paid_cents"]
                if payments and any(e["entry_type"] == "purchase" for e in payments["entries"])
                else None
            )
            if procurement.get("refund")
            else prior_paid,
            version_payable_cents=0
            if demand or procurement.get("refund")
            else procurement.get("total_cents"),
            refund_cents=(procurement.get("refund") or {}).get("amount_cents"),
            basis="frozen_approval_and_original_receipts",
        )
    current = record.get("current_gate")
    gate = next((g for g in record.get("gates", []) if g["gate_id"] == current), {})
    contract = gate.get("contract") or {}
    semantics = (
        "财务退款批准"
        if current == "finance" and kind == "refund"
        else "财务付款批准"
        if current == "finance"
        else "安全授权批准"
        if current in {"access", "security", "new_access", "identity"}
        else "HR 人事确认"
        if current in {"hr", "hr_confirmation"}
        else "主管业务确认"
        if current == "procurement" or contract.get("confirmation_only")
        else "本关资源批准"
    )
    if lifecycle:
        semantics = {
            "foundation": "职责交接确认",
            "access": "最小差异恢复确认"
            if lifecycle.get("undo_request_id")
            else "源岗位权限处理确认"
            if lifecycle.get("mode") == "role_change"
            else "权限回收确认",
            "new_access": "目标部门新增权限确认（安全授权批准）",
            "finance": "席位解绑确认",
            "identity": "账号停用确认",
        }.get(current, "查看已批准的办理范围")
    elif kind in {"onboarding", "onboarding_procurement"}:
        semantics = {
            "foundation": "基础资源确认（主管业务确认）",
            "access": "访问权限确认（安全授权批准）",
            "security": "高危权限确认（安全授权批准）",
        }.get(current, semantics)
    status = record.get("status")
    action = (
        semantics
        if record.get("can_decide") and status == "awaiting_approval"
        else "等待合格审批人"
        if status == "awaiting_approval"
        else "等待配置合格审批人"
        if status == "pending_assignment"
        else "等待后台办理或计划生效"
        if status in {"queued", "running", "scheduled"}
        else "核对原收据及剩余范围"
        if status in {"blocked", "cancelled", "expired"}
        else "查看办理记录"
    )
    if record.get("manual_closure"):
        action = "查看人工结案结果"
    elif record.get("manually_closed"):
        action = "原采购已人工结案，后续办理已停止"
    delivery = record.get("procurement_result")
    if (
        delivery is not None
        and record.get("manually_closed")
        and "allocatable_remaining" in delivery
    ):
        delivery = dict(
            delivery,
            allocatable_remaining={
                "quantity": None,
                "reason": (record.get("allocation_scope") or {}).get("reason"),
            },
        )
    return dict(
        schema_version=1,
        business_type=kind,
        title=("补正 · " if correction else "") + TITLES.get(kind, TITLES["unknown"]),
        status=status,
        fields=fields,
        financials=financials,
        checklist=checklist(kind, current, correction=correction),
        progress=dict(
            current_gate=current,
            waiting_reason=record.get("waiting_reason"),
            next_action=action,
            candidate_ids=record.get("candidate_ids", []),
            assignment_status="candidates_only" if record.get("candidate_ids") else "unassigned",
        ),
        approval=dict(
            semantics=semantics,
            confirmation_only=bool(contract.get("confirmation_only")),
            step_ids=list((contract.get("steps") or {}).keys()),
            plan_hash=record.get("plan_hash"),
            policy_version=procurement.get("policy_version") or onboarding.get("policy_version"),
            can_decide=bool(record.get("can_decide") and status == "awaiting_approval"),
        ),
        delivery=delivery,
        relations=record.get("procurement_relations", []),
    )


async def payment_evidence(conn, row, record):
    """Object-bound ledger entries and real receipts; cancellation never hides them."""
    context = row["snapshot"].get("procurement")
    if not context:
        return None
    entries = (record.get("execution") or {}).get("steps", [])
    keys = [e["key"] for e in entries if e.get("key")]
    keys += [o["receipt_key"] for o in (context.get("source_revision") or {}).get("orders", [])]
    keys += [o["receipt_key"] for o in context.get("reused_licenses", []) if o.get("receipt_key")]
    if (context.get("refund") or {}).get("payment_receipt_key"):
        keys.append(context["refund"]["payment_receipt_key"])
    demand = context.get("source_demand")
    if demand:
        # Traverse only the signed, same-tenant source demand, never a client supplied order.
        source = await (
            await conn.execute(
                "SELECT snapshot FROM approval_requests WHERE id=%s AND tenant=%s AND plan_hash=%s",
                (demand["request_id"], row["tenant"], demand["plan_hash"]),
            )
        ).fetchone()
        if source:
            retained = source["snapshot"].get("procurement", {}).get("source_revision") or {}
            keys += [o["receipt_key"] for o in retained.get("orders", [])]
            journal = await (
                await conn.execute(
                    "SELECT journal FROM execution_runs WHERE request_id=%s",
                    (demand["request_id"],),
                )
            ).fetchone()
            keys += [
                e["key"]
                for e in (journal or {}).get("journal", {}).get("steps", [])
                if e.get("key")
            ]
    rows = await (
        await conn.execute(
            "SELECT l.id,l.entry_type,l.order_id,l.amount_cents,l.idempotency_key "
            "FROM mockcorp_ledger l JOIN mockcorp_receipts r "
            "ON r.tenant=l.tenant AND r.key=l.idempotency_key "
            "WHERE l.tenant=%s AND l.idempotency_key=ANY(%s) "
            "AND r.status_code>=200 AND r.status_code<300 "
            "AND r.response->>'dry_run'='false' ORDER BY l.id",
            (row["tenant"], keys),
        )
    ).fetchall()
    return dict(
        confirmed_paid_cents=-sum(r["amount_cents"] for r in rows if r["entry_type"] == "purchase"),
        confirmed_refunded_cents=sum(
            r["amount_cents"] for r in rows if r["entry_type"] == "refund"
        ),
        has_unknown=(
            bool(record["procurement_result"].get("unknown_steps"))
            or bool(record["procurement_result"].get("pending_verification_seats"))
            if record.get("procurement_result") and "unknown_steps" in record["procurement_result"]
            else any(e.get("outcome_unknown") for e in entries)
        ),
        entries=[dict(r) for r in rows],
        basis="original_supplier_receipt_and_ledger",
    )
