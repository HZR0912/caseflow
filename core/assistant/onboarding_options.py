"""Authorized HR/template investigation and literal date proposals; no HR writes."""

import re
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from core.errors import ApprovalError
from core.graph.onboarding import PlanningRequest
from core.graph.onboarding_p5 import resolve_request, visible_people
from core.guardrails.slots import extract

LOCAL = ZoneInfo("Asia/Shanghai")

# D5-specific tool semantics, never personnel facts or substitute observations.
MODEL_READ_GUIDE = (
    "入职查询说明：people.query 只按姓名或人员编号子串过滤。"
    "查询当前范围人事记录时用空字符串，不要把 HR、人事、我 当作姓名搜索词；"
    "用户给出具体姓名时可用原姓名查询。同名或不完整结果须澄清。"
    "人员为空时提出 missing_evidence，等待合法 HR 确认，不制造记录。"
    "查到唯一明确人员后用其 ref 查询 templates，模板含当前岗位资源。"
    "具备人员和模板依据后提议 prepare_onboarding，evidence 同时引用人员和模板。"
    "附带多种商品时 catalog.query 可用空字符串读当前目录，再依据用户要求引用对应商品；"
    "商品事实用 field=item、source_field=item_id，候选 evidence 也引用这些商品。"
    "人事日期只引用 person.employment_start/employment_end，岗位只引用 template.job_role。"
    "模型提议不能写入 HR、修改模板或提交；用户仍须核对具体方案并明确确认。"
)


def goal(text, *, now=None):
    now = now or datetime.now(UTC)
    today = now.astimezone(LOCAL).date()
    try:
        values = extract(text, "provision_employee", today=today).values
    except ValueError:
        raise ApprovalError(422, "assistant_date_invalid") from None
    permission = re.search(r"权限(?:改为|改成|调整为|是)\s*(只读|读写|read|write)", text)
    if permission:
        values["permission"] = {"只读": "read", "读写": "write"}.get(permission[1], permission[1])
    role = re.search(r"岗位(?:改为|改成|调整为|是)\s*([\w\u4e00-\u9fff-]{1,50})", text)
    if role:
        values["role"] = role[1]
    resource = re.search(r"(?:仓库|项目)(?:改为|改成|调整为)\s*([\w\u4e00-\u9fff-]{1,100})", text)
    if resource:
        values["resource_change"] = resource[1]
    return {
        "server_date": today.isoformat(),
        "timezone": "Asia/Shanghai",
        "proposed": {
            k: v
            for k, v in values.items()
            if k in {"start_date", "end_date", "role", "permission", "resource_change"}
        },
        "source": "user_literal_interpreted_against_server_date",
    }


async def options(conversations, subject, sid):
    view = await conversations.get(subject, sid, business_context=True)
    if view["business_type"] != "onboarding":
        raise ApprovalError(409, "assistant_business_mismatch")
    service = conversations.approvals
    can_confirm_hr = subject.has_role("hr") and await service.permitted(
        subject, "organization.write"
    )
    text = view["turns"][-1]["content"] if view["turns"] else ""
    interpretation = goal("")
    for turn in view["turns"]:
        parsed = goal(turn["content"], now=datetime.fromisoformat(turn["created_at"]))
        interpretation["proposed"].update(parsed["proposed"])
    rows = (await visible_people(service, subject))["items"]
    result = []
    for raw in rows:
        row = dict(raw)
        row["source"] = {
            "kind": "hr_confirmed_and_role_template",
            "hr_version": row["version"],
            "confirmed_by": row["confirmed_by"],
            "confirmed_at": row["confirmed_at"],
            "template_version": row["template_version"],
        }
        row["ready"], row["blocker"] = True, None
        try:
            await resolve_request(
                service,
                subject,
                PlanningRequest(
                    text="核对入职候选", auto_execute=True, target_person_ids=[row["person_id"]]
                ),
            )
        except ApprovalError as exc:
            row["ready"], row["blocker"] = False, exc.detail
        row["requested_changes"] = {
            k: v
            for k, v in interpretation["proposed"].items()
            if str(v)
            != str(
                row.get(
                    {
                        "start_date": "employment_start",
                        "end_date": "employment_end",
                        "role": "job_role",
                        "permission": "permission",
                        "resource_change": "resource_change",
                    }[k]
                )
            )
        }
        async with service.connection() as conn:
            row["resources"] = []
            row["allowed_resources"] = []
            try:
                await service.validate_request_facts(
                    subject,
                    {
                        "department_id": row["department_id"],
                        "repo_id": row["repo_id"],
                        "project_id": row["project_id"],
                    },
                    conn=conn,
                )
            except ApprovalError:
                result.append(row)
                continue
            for collection, field in [("repos", "repo_id"), ("projects", "project_id")]:
                if row.get(field):
                    resource = await (
                        await conn.execute(
                            "SELECT state->%s->%s AS value FROM mockcorp_state WHERE tenant=%s",
                            (collection, row[field], subject.tenant),
                        )
                    ).fetchone()
                    row["resources"].append(
                        {
                            "kind": collection,
                            "id": row[field],
                            "name": ((resource or {}).get("value") or {}).get("name"),
                            "basis": "current_template_resource",
                        }
                    )
            if can_confirm_hr:
                allowed = await (
                    await conn.execute(
                        "SELECT o.kind,o.resource_id,s.state->"
                        "(CASE WHEN o.kind='repo_id' THEN 'repos' ELSE 'projects' END)"
                        "->o.resource_id AS value FROM org_systems o "
                        "JOIN mockcorp_state s ON s.tenant=o.tenant "
                        "JOIN mockcorp_resource_versions v ON v.tenant=o.tenant "
                        "AND v.collection=(CASE WHEN o.kind='repo_id' "
                        "THEN 'repos' ELSE 'projects' END) "
                        "AND v.resource_id=o.resource_id AND NOT v.deleted "
                        "WHERE o.tenant=%s AND o.department_id=%s "
                        "AND o.kind IN ('repo_id','project_id')",
                        (subject.tenant, row["department_id"]),
                    )
                ).fetchall()
                row["allowed_resources"] = [
                    {
                        "kind": r["kind"],
                        "id": r["resource_id"],
                        "name": (r["value"] or {}).get("name"),
                    }
                    for r in allowed
                ]
        result.append(row)
        if interpretation["proposed"].get("resource_change") in {
            r["name"] for r in row["resources"]
        }:
            row["requested_changes"].pop("resource_change", None)
    named = [r for r in result if r.get("display_name") and r["display_name"] in text]
    selected = [
        r["person_id"]
        for r in named
        if sum(n["display_name"] == r["display_name"] for n in result) == 1
    ]
    corrections = []
    async with service.connection() as conn:
        pending = await (
            await conn.execute(
                "SELECT id,source_id FROM workspace_corrections WHERE tenant=%s "
                "AND requester=%s AND business_type='onboarding' AND result_id IS NULL "
                "ORDER BY created_at DESC LIMIT 30",
                (subject.tenant, subject.id),
            )
        ).fetchall()
        for correction in pending:
            from core.graph.onboarding_continuation import source

            try:
                await service.row(conn, correction["source_id"], subject)
                original = await source(conn, service.cipher, subject, correction["id"])
            except ApprovalError as exc:
                corrections.append(
                    {
                        "id": correction["id"],
                        "source_id": correction["source_id"],
                        "ready": False,
                        "blocker": exc.detail,
                    }
                )
                continue
            procurement = original["row"]["snapshot"].get("procurement")
            proof = original["proof"].get("procurement") or {}
            lines = []
            if procurement and not procurement.get("source_demand"):
                # Include inherited paid items across generations, never copy a historic quote.
                by_item = {
                    s.arguments["item"]: {
                        "item_id": s.arguments["item"],
                        "quantity": 1,
                        "paid": False,
                    }
                    for s in original["plan"].steps
                    if s.operation == "money.create_order"
                }
                for paid in proof.get("orders", []):
                    by_item[paid["item_id"]]["paid"] = True
                lines = list(by_item.values())
            corrections.append(
                {
                    "id": correction["id"],
                    "source_id": correction["source_id"],
                    "ready": True,
                    "person_id": original["row"]["snapshot"]["onboarding_p5"]["hr_records"][0][
                        "person_id"
                    ],
                    "paid_cents": proof.get("paid_cents", 0),
                    "retained_count": len(original["outputs"]),
                    "source_demand": (procurement or {}).get("source_demand"),
                    "lines": lines,
                }
            )
    await conversations.get(subject, sid)
    return {
        "mode": "structured",
        "effect": "read_only",
        "people": result,
        "suggested_person_ids": selected,
        "interpretation": interpretation,
        "corrections": corrections,
        "waiting": None if result else "hr_confirmation_required",
        "hr_entry": "/approvals#new",
        "hr_confirmation_api": "/v1/onboarding/personnel",
        "template_confirmation_api": "/v1/onboarding/templates",
        "can_confirm_hr": can_confirm_hr,
    }
