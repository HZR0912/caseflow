"""D6 authorized inventory and qualified receivers; no personnel or resource mutation."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import httpx
from fastapi.encoders import jsonable_encoder

from core.access_lifecycle import personnel
from core.assets.accounts import qualified_account
from core.assets.auth import HEADER
from core.assets.contracts import InventoryRequest
from core.assets.scope import authorize
from core.assets.service import InventoryService, _borrow
from core.errors import ApprovalError
from core.graph.approval_service import digest
from core.memory.organization import ensure_active_member, managed_departments_for
from core.tools.grant import GrantError

MODEL_READ_GUIDE = """最多三次模型调用：people定向查询→personnel_context(person ref)→结论。
observations为空时必须先people定向查用户所指人员，不能预设重名、缺盘点或接收人。
只有实际人员查询返回多个候选或不完整时才select_person；完整且唯一时继续personnel_context。
有blockers或缺合格接收人则questions=[missing_evidence]，不生成候选。
候选action=prepare_offboarding/prepare_role_change，evidence同时引用person/context条目ref，
同时给personnel_goal：operation=offboarding/role_change/temporary_access；后两者intent均为role_change。
person/context用观察ref。effective_text只摘用户时间词如“现在”；target_role_text摘模板job_role；
expires_text只摘原文时间词如“10分钟后”，不含“到期”。不输出facts或编造ID/日期。
handover复制实际resource_index/candidate_index；只选requires_handover=true：离职全部选，
转岗选源模板repo_id仓库和project_id下未结工单，逐项建议合格接收人；临时授权为空。
模板来自当前可读目录；临时授权保留现有权限，不替接收人确认。"""


def model_view(context):
    """Only omit opaque binding metadata; full observations remain in the durable run/compiler."""
    value = deepcopy(context)
    for observation in value.get("observations", []):
        for key in ("observed_at", "expires_at", "version_digest", "query", "effect"):
            observation.pop(key, None)
        if observation["kind"] != "personnel_context":
            continue
        for item in observation["items"]:
            data = item["data"]
            for key in ("snapshot_id", "snapshot_version", "server_time", "systems"):
                data.pop(key, None)
            for resource in data["resources"]:
                for key in ("resource_id", "version"):
                    resource.pop(key, None)
                resource["facts"] = {
                    k: v
                    for k, v in resource["facts"].items()
                    if k in {"id", "repo_id", "project_id", "unfinished", "name", "title"}
                }
                for candidate in resource["candidates"]:
                    for key in ("qualification_version", "account_id"):
                        candidate.pop(key, None)
    return value


async def verify_inventory(tools, inventory, snapshot):
    """Read provider versions through the same scoped protocol; GET never creates snapshots."""
    body = InventoryRequest(person_id=snapshot.person_id)
    _, token = await inventory.issue(tools.subject, body)
    async with (
        httpx.AsyncClient() if inventory.client is None else _borrow(inventory.client) as client
    ):

        async def verify(system, saved):
            if saved.version is None:
                return
            response = await client.post(
                inventory.base_url + "/v1/inventory/page",
                json=dict(system=system, person_id=snapshot.person_id, page_size=50, cursor=None),
                headers={"Authorization": tools.request.headers["authorization"], HEADER: token},
                timeout=5,
            )
            if response.status_code != 200 or response.json().get("version") != saved.version:
                raise ApprovalError(409, "assistant_personnel_inventory_changed")

        await asyncio.gather(*(verify(s, v) for s, v in snapshot.systems.items()))


async def observe(tools, person, saved=None, *, verify_external=True):
    inventory = tools.inventory or InventoryService(
        tools.service,
        tools.settings.provider_grant_secret.get_secret_value(),
        tools.settings.mockcorp_url,
    )
    if saved:
        snapshot = await inventory.get(tools.subject, saved["snapshot_id"])
        if verify_external:
            await verify_inventory(tools, inventory, snapshot)
    else:
        snapshot = await inventory.create(
            tools.subject,
            InventoryRequest(person_id=person["person_id"]),
            tools.request.headers["authorization"],
        )
    blockers, resources = [], []
    async with tools.service.connection() as conn:
        member = await personnel.target(conn, tools.subject, person["person_id"])
        await personnel.permit(conn, tools.service, tools.subject, member, "personnel.read")
        departments = await managed_departments_for(conn, tools.subject)
        hr = await (
            await conn.execute(
                "SELECT person_id,display_name,job_role,status,version,employment_start,"
                "employment_end,confirmed_by,confirmed_at FROM hr_personnel_records "
                "WHERE tenant=%s AND person_id=%s",
                (tools.subject.tenant, person["person_id"]),
            )
        ).fetchone()
        if not hr or hr["status"] != "confirmed":
            blockers.append("hr_confirmation_required")
        elif hr["employment_end"] < datetime.now(ZoneInfo("Asia/Shanghai")).date():
            blockers.append("hr_employment_expired")
        if hr:
            confirmer = tools.service.current_subject(hr["confirmed_by"], tools.subject.tenant)
            if (
                not confirmer
                or not confirmer.active
                or not confirmer.has_role("hr")
                or not await ensure_active_member(conn, confirmer)
                or member["department_id"] not in await managed_departments_for(conn, confirmer)
            ):
                blockers.append("hr_confirmation_revoked")
        templates = await (
            await conn.execute(
                "SELECT department_id,job_role,repo_id,project_id,permission,version "
                "FROM onboarding_templates WHERE tenant=%s AND department_id=ANY(%s) AND active "
                "ORDER BY department_id,job_role LIMIT 41",
                (tools.subject.tenant, sorted(set([member["department_id"], *departments]))),
            )
        ).fetchall()
        if len(templates) > 40:
            blockers.append("template_scope_too_large")
        for system, value in snapshot.systems.items():
            if not value.complete:
                blockers.append(system + ":inventory_incomplete:" + ",".join(value.unknown_reasons))
            for resource in value.items:
                if resource.protected or resource.unknown_reasons:
                    blockers.append(system + "/" + resource.id + ":protected_or_unknown")
                facts = resource.facts
                requires = (
                    resource.resource_type == "repository"
                    and bool(
                        set(facts.get("owner_account_ids", []))
                        & {
                            a.facts.get("external_id")
                            for a in value.items
                            if a.resource_type == "account"
                        }
                    )
                ) or (resource.resource_type == "ticket" and facts.get("unfinished"))
                candidates = []
                if requires:
                    rows = await (
                        await conn.execute(
                            "SELECT a.external_id,l.person_id FROM mockcorp_accounts a "
                            "JOIN asset_account_links l USING(tenant,system,external_id) "
                            "WHERE a.tenant=%s AND a.system=%s AND a.department_id=%s "
                            "AND l.status='confirmed' AND l.person_id!=%s "
                            "ORDER BY l.person_id,a.external_id LIMIT 41",
                            (
                                tools.subject.tenant,
                                system,
                                member["department_id"],
                                person["person_id"],
                            ),
                        )
                    ).fetchall()
                    for row in rows[:40]:
                        try:
                            _, readable = await authorize(
                                conn, tools.service.policy, tools.subject, row["person_id"]
                            )
                            if not readable:
                                continue
                            account = await qualified_account(
                                conn,
                                tools.subject.tenant,
                                system,
                                row["external_id"],
                                member["department_id"],
                                receiver=True,
                            )
                            isolated = await (
                                await conn.execute(
                                    "SELECT 1 FROM access_lifecycle_fences "
                                    "WHERE tenant=%s AND subject_id=%s AND active",
                                    (tools.subject.tenant, row["person_id"]),
                                )
                            ).fetchone()
                            if isolated:
                                continue
                            if system == "code":
                                joined = await (
                                    await conn.execute(
                                        "SELECT 1 FROM mockcorp_state s,"
                                        "LATERAL jsonb_each(s.state->'members') m "
                                        "WHERE s.tenant=%s AND m.value->>'repo_id'=%s "
                                        "AND m.value->>'user_id'=%s",
                                        (
                                            tools.subject.tenant,
                                            facts.get("id", facts.get("external_id")),
                                            account["identity_user_id"],
                                        ),
                                    )
                                ).fetchone()
                                if not joined:
                                    continue
                            candidates.append(
                                dict(
                                    candidate_index=len(candidates),
                                    person_id=row["person_id"],
                                    account_id=row["external_id"],
                                    qualification_version=digest(dict(account)),
                                )
                            )
                        except GrantError as exc:
                            if exc.status not in {403, 409}:
                                raise
                resources.append(
                    dict(
                        resource_index=len(resources),
                        system=system,
                        resource_id=resource.id,
                        resource_type=resource.resource_type,
                        version=resource.version,
                        protected=resource.protected,
                        facts={
                            k: v
                            for k, v in facts.items()
                            if k
                            in {
                                "repo_id",
                                "project_id",
                                "permission",
                                "owner_account_ids",
                                "assignee_id",
                                "unfinished",
                                "active",
                                "name",
                                "title",
                                "id",
                                "external_id",
                            }
                        },
                        requires_handover=bool(requires),
                        candidates=candidates,
                    )
                )
    return jsonable_encoder(
        dict(
            person_id=person["person_id"],
            department_id=member["department_id"],
            snapshot_id=snapshot.id,
            snapshot_version=digest(snapshot.model_dump(mode="json")),
            server_time=saved["server_time"] if saved else datetime.now(UTC).isoformat(),
            hr=hr,
            templates=templates[:40],
            resources=resources,
            blockers=sorted(set(blockers)),
            systems={
                s: dict(status=v.status, complete=v.complete, version=v.version)
                for s, v in snapshot.systems.items()
            },
        )
    )
