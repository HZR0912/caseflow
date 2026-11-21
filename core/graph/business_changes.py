"""Allowlisted values from an already authorized, redacted approval preview."""

FIELDS = {
    "members": {"permission": "权限"},
    "users": {"active": "账号状态"},
    "seats": {"active": "席位状态"},
    "orders": {"quantity": "购买数量", "total_cents": "应付金额", "currency": "币种"},
    "refunds": {"amount_cents": "退款金额", "currency": "币种"},
}


def allowed_diff(changes):
    """Supplier projection: no identifiers, free text or nested values cross the boundary."""
    result = []
    for change in changes if isinstance(changes, list) else []:
        if not isinstance(change, dict) or change.get("collection") not in FIELDS:
            continue
        item = {"collection": change["collection"]}
        for side in ("before", "after"):
            raw = change.get(side)
            item[side] = (
                None
                if raw is None
                else {
                    field: raw[field]
                    for field in FIELDS[change["collection"]]
                    if isinstance(raw, dict)
                    and field in raw
                    and value(field, raw) != "未提供，无法核验"
                }
            )
        if any(item[side] for side in ("before", "after")):
            result.append(item)
    return result


def value(field, resource):
    if resource is None:
        return "不存在"
    if not isinstance(resource, dict) or field not in resource:
        return "未提供，无法核验"
    raw = resource[field]
    if field == "permission":
        return {"read": "只读", "write": "读写", "admin": "管理员"}.get(
            raw if isinstance(raw, str) else "", "未提供，无法核验"
        )
    if field == "active" and type(raw) is bool:
        return "有效" if raw else "已停用"
    if field == "currency" and raw == "CNY":
        return "人民币（CNY）"
    if type(raw) is int and raw >= 0:
        if field == "quantity":
            return str(raw)
        if field.endswith("_cents") and resource.get("currency", "CNY") == "CNY":
            return f"¥{raw // 100}.{raw % 100:02d}（CNY）"
    return "未提供，无法核验"


def preview_changes(snapshot):
    result = []
    preview = snapshot.get("preview") or {}
    for step in preview.get("business_diff", preview.get("steps", [])):
        changes = step.get("diff")
        if not isinstance(changes, list):
            continue
        for change in changes:
            if not isinstance(change, dict):
                continue
            for field, label in FIELDS.get(change.get("collection"), {}).items():
                before, after = change.get("before", {}), change.get("after", {})
                if not any(isinstance(r, dict) and field in r for r in (before, after)):
                    continue
                if (
                    before is not None
                    and after is not None
                    and value(field, before) == value(field, after)
                ):
                    continue
                result.append(
                    dict(
                        step_id=step.get("step_id"),
                        basis="preview",
                        status=step.get("status"),
                        field=field,
                        label=label,
                        before=value(field, before),
                        after=value(field, after),
                    )
                )
    return result


async def confirmed_changes(conn, row, journal):
    """Publish values only after the journal and original receipt agree on success."""
    result = []
    for entry in (journal or {}).get("steps", []):
        if entry.get("status") != "succeeded" or entry.get("outcome_unknown"):
            continue
        receipt = await (
            await conn.execute(
                "SELECT status_code,response FROM mockcorp_receipts WHERE tenant=%s AND key=%s",
                (row["tenant"], entry.get("key")),
            )
        ).fetchone()
        response = (receipt or {}).get("response") or {}
        if (
            not receipt
            or receipt["status_code"] != 201
            or response.get("operation") != entry.get("operation")
            or response.get("dry_run") is not False
            or {"id": response.get("result", {}).get("id")} != entry.get("result")
        ):
            continue
        projected = preview_changes(
            {
                "preview": {
                    "business_diff": [
                        {
                            "step_id": entry["step_id"],
                            "status": "succeeded",
                            "diff": allowed_diff(response.get("diff", [])),
                        }
                    ]
                }
            }
        )
        result.extend({**change, "basis": "receipt"} for change in projected)
    return result


async def handover_projection(
    conn, service, subject, row, checklist, recipients, effects, *, receiver_only
):
    """Resolve names only after the caller has cropped this request's resource list."""
    from core.assets.scope import authorize
    from core.tools.grant import GrantError

    labels = {"code": "代码仓库", "ticket": "工单", "identity": "账号", "money": "软件席位"}
    permissions = {}
    for system in {item["system"] for item in checklist}:
        try:
            _, permissions[system] = await authorize(
                conn, service.policy, subject, row["person_id"], system=system
            )
        except GrantError as exc:
            if exc.status != 403:
                raise
            permissions[system] = False

    async def person_name(system, identifier):
        if not isinstance(identifier, str) or not identifier:
            return "未提供，无法核验"
        match = await (
            await conn.execute(
                "SELECT l.person_id,m.department_id,m.active,h.display_name,"
                "s.state->'users'->a.identity_user_id->>'display_name' AS account_name "
                "FROM asset_account_links l JOIN mockcorp_accounts a "
                "USING(tenant,system,external_id) "
                "JOIN org_members m ON m.tenant=l.tenant AND m.id=l.person_id "
                "LEFT JOIN hr_personnel_records h ON h.tenant=m.tenant AND h.person_id=m.id "
                "LEFT JOIN mockcorp_state s ON s.tenant=l.tenant "
                "WHERE l.tenant=%s AND l.system=%s AND l.status='confirmed' "
                "AND (l.external_id=%s OR a.identity_user_id=%s)",
                (row["tenant"], system, identifier, identifier),
            )
        ).fetchall()
        if len(match) != 1:
            return "人员关联未知，待核对"
        person = match[0]
        if person["person_id"] != subject.id and (
            receiver_only
            or not permissions.get(system)
            or person["department_id"] != row["department_id"]
        ):
            return "无权查看人员"
        name = person["display_name"] or person["account_name"]
        return (str(name)[:100] if name else "人员名称未提供") + (
            "（已停用）" if not person["active"] else ""
        )

    result = []
    for item in checklist:
        system, resource_id = item["system"], item["resource_id"]
        kind, _, identifier = resource_id.partition(":")
        own = next(
            (r for r in recipients if r["system"] == system and r["resource_id"] == resource_id),
            None,
        )
        visible = permissions.get(system, False) or bool(
            receiver_only and own and own["person_id"] == subject.id
        )
        projection = {
            **item,
            "system_label": labels.get(system, "业务系统"),
            "object_name": "无权查看对象名称",
            "object_status": "forbidden",
            "business_changes": [],
        }
        if visible and kind in {"repository", "ticket"}:
            collection = "repos" if kind == "repository" else "tickets"
            current = await (
                await conn.execute(
                    "SELECT state->%s->%s AS value FROM mockcorp_state WHERE tenant=%s",
                    (collection, identifier, row["tenant"]),
                )
            ).fetchone()
            value = (current or {}).get("value")
            if value is None:
                revision = await (
                    await conn.execute(
                        "SELECT deleted FROM mockcorp_resource_versions WHERE tenant=%s "
                        "AND collection=%s AND resource_id=%s",
                        (row["tenant"], collection, identifier),
                    )
                ).fetchone()
                deleted = bool(revision and revision["deleted"])
                projection.update(
                    object_status="deleted" if deleted else "unknown",
                    object_name="对象已删除" if deleted else "对象未知，待核对",
                )
            else:
                parent = identifier if kind == "repository" else value.get("project_id")
                owned = await (
                    await conn.execute(
                        "SELECT 1 FROM org_systems WHERE tenant=%s AND department_id=%s "
                        "AND kind=%s AND resource_id=%s",
                        (
                            row["tenant"],
                            row["department_id"],
                            "repo_id" if kind == "repository" else "project_id",
                            parent,
                        ),
                    )
                ).fetchone()
                if not owned:
                    result.append(projection)
                    continue
                projection.update(
                    object_status="known",
                    object_name=str(value.get("name") or value.get("title") or "对象名称未提供")[
                        :100
                    ],
                )
                field = "owner_account_ids" if kind == "repository" else "assignee_id"
                label = "仓库负责人" if kind == "repository" else "工单接收人"
                changes = []
                for effect in effects:
                    if effect["system"] != system or effect["resource_id"] != resource_id:
                        continue
                    for change in effect["changes"]:
                        if field in (change.get("before") or {}) or field in (
                            change.get("after") or {}
                        ):
                            changes.append(
                                (
                                    "receipt" if effect["confirmed"] else "unknown",
                                    change.get("before"),
                                    change.get("after"),
                                )
                            )
                if not changes and own:
                    before = value
                    if kind == "repository":
                        metadata = await (
                            await conn.execute(
                                "SELECT data FROM mockcorp_asset_metadata WHERE tenant=%s "
                                "AND system='code' AND resource_id=%s",
                                (row["tenant"], identifier),
                            )
                        ).fetchone()
                        before = (metadata or {}).get("data", {})
                    owners = None
                    if kind == "repository" and isinstance(before.get(field), list):
                        source_accounts = await (
                            await conn.execute(
                                "SELECT external_id FROM asset_account_links WHERE tenant=%s "
                                "AND person_id=%s AND system='code' AND status='confirmed'",
                                (row["tenant"], row["person_id"]),
                            )
                        ).fetchall()
                        sources = {a["external_id"] for a in source_accounts}
                        owners = sorted((set(before[field]) - sources) | {own["account_id"]})
                    changes.append(
                        (
                            "unknown"
                            if item.get("execution_status")
                            in {"running", "unknown", "outcome_unknown", "failed"}
                            else "preview",
                            before,
                            {field: owners if kind == "repository" else own["account_id"]},
                        )
                    )
                for basis, before, after in changes:
                    values = []
                    for side in (before, after):
                        raw = (side or {}).get(field)
                        ids = raw if isinstance(raw, list) else [raw]
                        values.append(
                            "、".join([await person_name(system, i) for i in ids])
                            if ids
                            else "未提供，无法核验"
                        )
                    projection["business_changes"].append(
                        dict(basis=basis, label=label, before=values[0], after=values[1])
                    )
        elif visible:
            projection.update(
                object_name=labels.get(system, "业务对象") + "（名称未提供）",
                object_status="unknown",
            )
        result.append(projection)
    return result
