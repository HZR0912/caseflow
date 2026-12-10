"""Read-only projection of unfinished requests in the current conversation's business."""

from core.access_lifecycle import personnel
from core.assistant.followup import progress
from core.errors import ApprovalError
from core.graph.onboarding_continuation import source as onboarding_source

OPERATION_LABELS = {
    "identity.create_user": "账号",
    "identity.create_mailbox": "邮箱",
    "code.invite_member": "仓库权限",
    "ticket.create_ticket": "入职工单",
    "money.create_order": "订单",
    "money.bind_seat": "席位",
}
DEFAULT_OPERATION_LABEL = "其他事项"
STOPPED_STATUSES = {"blocked", "cancelled", "expired", "rejected", "failed"}
SUCCEEDED_STATUSES = {"succeeded", "completed", "recovery_completed"}
LIMIT = 5


def _op_label(operation: str | None) -> str:
    return OPERATION_LABELS.get(operation or "", DEFAULT_OPERATION_LABEL)


def _step_labels(plan_steps, exec_steps, *, done_ids: set[str] | None = None):
    if done_ids is not None:
        done = list(dict.fromkeys(_op_label(s.operation) for s in plan_steps if s.id in done_ids))
        remaining = list(
            dict.fromkeys(_op_label(s.operation) for s in plan_steps if s.id not in done_ids)
        )
        return done, remaining
    exec_by_id = {s.get("step_id"): s for s in exec_steps if s.get("step_id")}
    if plan_steps:
        done = list(
            dict.fromkeys(
                _op_label(s.get("operation"))
                for s in plan_steps
                if exec_by_id.get(s.get("id"), {}).get("status") == "succeeded"
            )
        )
        remaining = list(
            dict.fromkeys(
                _op_label(s.get("operation"))
                for s in plan_steps
                if exec_by_id.get(s.get("id"), {}).get("status") != "succeeded"
            )
        )
        return done, remaining
    done = list(
        dict.fromkeys(
            _op_label(s.get("operation")) for s in exec_steps if s.get("status") == "succeeded"
        )
    )
    remaining = list(
        dict.fromkeys(
            _op_label(s.get("operation")) for s in exec_steps if s.get("status") != "succeeded"
        )
    )
    return done, remaining


def _target_label(business_type: str, record: dict) -> str:
    snapshot = record.get("snapshot") or {}
    if business_type == "onboarding":
        hr_records = (snapshot.get("onboarding_p5") or {}).get("hr_records") or []
        names = [
            r.get("display_name") or r.get("person_id")
            for r in hr_records
            if r.get("display_name") or r.get("person_id")
        ]
        if names:
            return "、".join(dict.fromkeys(names))
        return "员工"
    if business_type == "procurement":
        proc = snapshot.get("procurement") or {}
        items = [*(proc.get("quotes") or []), *(proc.get("reused_licenses") or [])]
        names = [i.get("name") for i in items if i.get("name")]
        if names:
            return "、".join(dict.fromkeys(names))
        return "软件"
    return record.get("target_person_id") or "员工"


async def _approval_items(
    conversations, subject, business_type: str, *, details_only=()
) -> list[dict]:
    service = conversations.approvals
    from core.procurement.manual_closure import load_manual_closures

    rows = await service.list(subject, limit=200)
    closed = {}
    if business_type == "procurement":
        async with service.connection() as conn:
            closed = await load_manual_closures(conn, subject.tenant, [row["id"] for row in rows])
    items: list[dict] = []
    for summary_row in rows:
        if summary_row["id"] in closed or summary_row.get("requester") != subject.id:
            continue
        if summary_row.get("business_type") != business_type:
            continue
        if summary_row.get("status") in SUCCEEDED_STATUSES:
            continue
        rid = summary_row["id"]
        try:
            record = await service.get(rid, subject)
        except ApprovalError as exc:
            if exc.status in {403, 404}:
                continue
            raise
        if record.get("requester") != subject.id:
            continue
        if record.get("business_type") != business_type:
            continue
        if record.get("status") in SUCCEEDED_STATUSES:
            continue
        corrections = record.get("corrections") or []
        if any(c.get("source_id") == rid and c.get("result_id") for c in corrections):
            continue
        if business_type == "procurement" and any(
            rel.get("kind") == "revision" and rel.get("direction") == "successor"
            for rel in record.get("procurement_relations") or []
        ):
            continue

        business = record.get("business") or {}
        state, label = progress(record, business)
        if state == "succeeded":
            continue
        plan_steps = ((record.get("snapshot") or {}).get("plan") or {}).get("steps") or []
        exec_steps = (record.get("execution") or {}).get("steps") or []
        done, remaining = _step_labels(plan_steps, exec_steps)
        has_unknown = state == "unknown" or any(s.get("outcome_unknown") for s in exec_steps)
        stopped = (
            record.get("status") in STOPPED_STATUSES
            or bool(record.get("expired"))
            or state
            in {
                "cancelled",
                "expired",
                "rejected",
                "superseded",
                "partial",
                "unassigned",
                "blocked",
            }
        )

        entry = {
            "request_ref": {"kind": "approval", "id": rid},
            "business_type": business_type,
            "target": _target_label(business_type, record),
            "state": "unknown" if has_unknown else state,
            "label": "结果未知，待原键核对" if has_unknown else label,
            "done": done,
            "remaining": remaining,
            "case": "running",
            "href": f"#/workspace/requests/{rid}",
        }

        if has_unknown:
            entry["case"] = "unknown"
        elif stopped:
            pending = [
                c for c in corrections if c.get("source_id") == rid and not c.get("result_id")
            ]
            resumable_cid = None
            retained_count = 0
            if pending and business_type == "onboarding":
                cid = pending[-1]["id"]
                try:
                    async with service.connection() as conn:
                        original = await onboarding_source(conn, service.cipher, subject, cid)
                    resumable_cid = cid
                    retained_count = len(original["outputs"])
                    done, remaining = _step_labels(
                        original["plan"].steps, [], done_ids=set(original["outputs"])
                    )
                    entry["done"] = done
                    entry["remaining"] = remaining
                except ApprovalError:
                    resumable_cid = None
            elif pending and business_type == "procurement" and rid not in details_only:
                rev_scope = record.get("revision_scope") or {}
                if rev_scope.get("available") is True:
                    resumable_cid = pending[-1]["id"]
                    orders = rev_scope.get("orders") or []
                    seats = rev_scope.get("seats") or []
                    retained_count = len(orders) + len(seats)
                    inherited_done = [
                        *(["订单"] if orders else []),
                        *(["席位"] if seats else []),
                    ]
                    if inherited_done:
                        entry["done"] = list(dict.fromkeys([*inherited_done, *entry["done"]]))

            if resumable_cid:
                entry["case"] = "resumable"
                entry["correction_id"] = resumable_cid
                entry["retained_count"] = retained_count
            else:
                entry["case"] = "returned_unverified" if pending else "needs_return"

        items.append(entry)
        if len(items) >= LIMIT:
            break
    return items


async def _personnel_items(conversations, subject, business_type: str) -> list[dict]:
    service = conversations.approvals
    listed = (await personnel.list_requests(service, subject))["items"]
    items: list[dict] = []
    for summary_row in listed:
        if summary_row.get("mode") != business_type:
            continue
        if summary_row.get("status") in SUCCEEDED_STATUSES:
            continue
        rid = summary_row["id"]
        try:
            record = await personnel.get(service, subject, rid)
        except ApprovalError as exc:
            if exc.status in {403, 404}:
                continue
            raise
        if record.get("requester") != subject.id:
            continue
        if record.get("mode") != business_type:
            continue
        if record.get("status") in SUCCEEDED_STATUSES:
            continue

        corrections = record.get("corrections") or []
        approval_view = record.get("approval_view")
        exec_record = approval_view or record
        exec_steps = (exec_record.get("execution") or {}).get("steps") or []
        has_unknown = any(s.get("outcome_unknown") for s in exec_steps)
        exec_info = record.get("execution")
        source_ids = {
            rid,
            *([exec_info["id"]] if exec_info and exec_info.get("id") else []),
            *([approval_view["id"]] if approval_view and approval_view.get("id") else []),
        }

        if record.get("status") == "superseded":
            pending = [
                c
                for c in corrections
                if c.get("source_id") in source_ids and not c.get("result_id")
            ]
            if not pending and not has_unknown:
                continue
            if any(c.get("source_id") in source_ids and c.get("result_id") for c in corrections):
                continue

        business = (approval_view or {}).get("business") or {
            "business_type": business_type,
            "status": record["status"],
        }
        state, label = progress(record, business)
        if state == "succeeded":
            continue
        if has_unknown:
            state, label = "unknown", "结果未知，待原键核对"

        plan_steps = ((approval_view or {}).get("snapshot") or {}).get("plan", {}).get(
            "steps"
        ) or []
        if plan_steps or exec_steps:
            done, remaining = _step_labels(plan_steps, exec_steps)
        else:
            checklist = record.get("checklist") or []
            done = (
                ["其他事项"]
                if any(item.get("execution_status") == "confirmed" for item in checklist)
                else []
            )
            remaining = (
                ["其他事项"]
                if any(
                    item.get("execution_status") not in {"confirmed", "retain", "pending_disposal"}
                    for item in checklist
                )
                else []
            )

        stopped = (
            record.get("status")
            in {*STOPPED_STATUSES, "superseded", "manual_required", "partial_complete"}
            or (approval_view or {}).get("status") in STOPPED_STATUSES
            or state in {"cancelled", "expired", "rejected", "superseded", "partial", "blocked"}
        )

        entry = {
            "request_ref": {"kind": "personnel", "id": rid},
            "business_type": business_type,
            "target": _target_label(business_type, record),
            "state": state,
            "label": label,
            "done": done,
            "remaining": remaining,
            "case": "running",
            "href": f"#/workspace/personnel/{rid}",
        }

        if has_unknown:
            entry["case"] = "unknown"
        elif stopped:
            pending = [
                c
                for c in corrections
                if c.get("source_id") in source_ids and not c.get("result_id")
            ]
            resumable_cid = None
            retained_count = 0
            if pending:
                corr = pending[-1]
                valid = corr.get("business_type") == business_type
                if exec_info:
                    if (
                        not approval_view
                        or approval_view.get("status") not in STOPPED_STATUSES
                        or (
                            corr.get("source_kind") == "approval"
                            and approval_view.get("plan_hash") != corr.get("source_version")
                        )
                    ):
                        valid = False
                    else:
                        async with service.connection() as conn:
                            successor = await (
                                await conn.execute(
                                    "SELECT 1 FROM personnel_requests WHERE tenant=%s "
                                    "AND parent_execution_id=%s LIMIT 1",
                                    (subject.tenant, exec_info["id"]),
                                )
                            ).fetchone()
                        if successor:
                            valid = False
                if valid:
                    resumable_cid = corr["id"]
                    retained_count = len(
                        [s for s in exec_steps if s.get("status") == "succeeded"]
                    ) + len((exec_info or {}).get("retained_effects") or [])
            if resumable_cid:
                entry["case"] = "resumable"
                entry["correction_id"] = resumable_cid
                entry["retained_count"] = retained_count
            else:
                entry["case"] = "returned_unverified" if pending else "needs_return"

        items.append(entry)
        if len(items) >= LIMIT:
            break
    return items


async def _discarded_sources(conversations, sid, view):
    if not view.get("successor_discarded_since_version"):
        return set()
    from core.assistant.successor_discard import DISCARDED

    async with conversations.approvals.connection() as conn:
        rows = await (
            await conn.execute(
                "SELECT data->>'source_request_id' AS source_id FROM assistant_events "
                "WHERE session_id=%s AND kind=%s AND (data->>'version')::bigint<=%s",
                (sid, DISCARDED, view["version"]),
            )
        ).fetchall()
    return {row["source_id"] for row in rows}


async def unfinished(conversations, subject, sid) -> list[dict]:
    view = await conversations.get(subject, str(sid))
    business_type = view["business_type"]
    if business_type in ("onboarding", "procurement"):
        return await _approval_items(
            conversations,
            subject,
            business_type,
            details_only=await _discarded_sources(conversations, str(sid), view),
        )
    if business_type in ("offboarding", "role_change"):
        return await _personnel_items(conversations, subject, business_type)
    return []
