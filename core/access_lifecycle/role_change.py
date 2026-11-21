"""Versioned job-template differences for bounded personnel role changes."""

from datetime import UTC, datetime, time
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from core.errors import ApprovalError
from core.graph.contracts import Plan, PlanStep
from core.tools.preview_auth import digest


async def templates(conn, row, *, lock=False):
    current = await (
        await conn.execute(
            "SELECT * FROM hr_personnel_records WHERE tenant=%s AND person_id=%s"
            + (" FOR SHARE" if lock else ""),
            (row["tenant"], row["person_id"]),
        )
    ).fetchone()
    if not current or current["status"] != "confirmed":
        raise ApprovalError(409, "role_change_current_job_unconfirmed")
    if current["employment_end"] < datetime.now(ZoneInfo("Asia/Shanghai")).date():
        raise ApprovalError(409, "role_change_current_employment_expired")
    result = []
    for department, role in (
        (row["department_id"], current["job_role"]),
        (row["facts"]["target_department_id"], row["facts"]["target_job_role"]),
    ):
        template = await (
            await conn.execute(
                "SELECT department_id,job_role,version,repo_id,project_id,permission,active "
                "FROM onboarding_templates WHERE tenant=%s AND department_id=%s AND job_role=%s"
                + (" FOR SHARE" if lock else ""),
                (row["tenant"], department, role),
            )
        ).fetchone()
        if not template or not template["active"]:
            raise ApprovalError(409, "role_change_template_unconfirmed")
        result.append(dict(template))
    binding = {
        "hr_version": current["version"],
        "templates": result,
        "authorization_valid_until": datetime.combine(
            current["employment_end"], time.max, ZoneInfo("Asia/Shanghai")
        )
        .astimezone(UTC)
        .isoformat(),
    }
    if row["facts"].get("temporary_access"):
        expiry = datetime.fromisoformat(row["facts"]["access_expires_at"])
        effective = datetime.fromisoformat(row["facts"]["proposed_effective_at"])
        if expiry <= max(datetime.now(UTC), effective) or expiry > datetime.fromisoformat(
            binding["authorization_valid_until"]
        ):
            raise ApprovalError(409, "temporary_access_term_outside_current_hr_contract")
        binding["authorization_valid_until"] = expiry.astimezone(UTC).isoformat()
        binding["temporary_access"] = True
    from core.assets.evidence import current_parent_bindings

    binding["resources"] = []
    for template in result:
        for system, collection, field in (
            ("code", "members", "repo_id"),
            ("ticket", "tickets", "project_id"),
        ):
            binding["resources"].extend(
                await current_parent_bindings(
                    conn,
                    row["tenant"],
                    system,
                    [{"collection": collection, "before": None, "after": {field: template[field]}}],
                    template["department_id"],
                    [template[field]],
                )
            )
    if result[0]["department_id"] != result[1]["department_id"]:
        version = await (
            await conn.execute(
                "SELECT version FROM org_versions WHERE tenant=%s",
                (row["tenant"],),
            )
        ).fetchone()
        leaders = await (
            await conn.execute(
                "SELECT id FROM org_members WHERE tenant=%s AND department_id=%s "
                "AND active AND is_lead ORDER BY id",
                (row["tenant"], result[1]["department_id"]),
            )
        ).fetchall()
        if not leaders:
            raise ApprovalError(409, "role_change_destination_manager_unassigned")
        if len(leaders) != 1:
            raise ApprovalError(409, "role_change_destination_manager_unconfirmed")
        binding["directory"] = {
            "version": version["version"] if version else 0,
            "manager_id": leaders[0]["id"],
        }
    return binding


async def ensure_reviewers(conn, service, row):
    for side, department in (
        ("source", row["department_id"]),
        ("destination", row["facts"]["target_department_id"]),
    ):
        leaders = await (
            await conn.execute(
                "SELECT id FROM org_members WHERE tenant=%s AND department_id=%s "
                "AND active AND is_lead",
                (row["tenant"], department),
            )
        ).fetchall()
        if not any(
            (actor := service.current_subject(m["id"], row["tenant"]))
            and actor.active
            and actor.has_role("team_lead")
            and actor.id not in {row["requester"], row["person_id"]}
            for m in leaders
        ):
            raise ApprovalError(409, "role_change_" + side + "_reviewer_unassigned")


async def transform(conn, row, dispositions, plan, snapshot):
    binding = await templates(conn, row)
    new = binding["templates"][1]
    for item in dispositions:
        resource = next(
            (r for r in snapshot.systems[item.system].items if r.id == item.resource_id), None
        )
        if resource and item.system in {"code", "ticket"}:
            item.actual = {
                k: v
                for k, v in resource.facts.items()
                if k
                in {
                    "repo_id",
                    "project_id",
                    "permission",
                    "owner_account_ids",
                    "assignee_id",
                    "unfinished",
                    "name",
                    "title",
                }
            }
    revised = []
    for step in plan.steps if plan else []:
        if step.operation != "code.revoke_member":
            if step.operation not in {"code.transfer_owner", "ticket.transfer_assignee"}:
                raise ApprovalError(409, "role_change_unsupported_difference")
            revised.append(step)
            continue
        resource = next(
            r for r in snapshot.systems["code"].items if r.id == step.arguments["resource_id"]
        )
        if resource.facts["repo_id"] != new["repo_id"]:
            revised.append(step)
            continue
        args = {**step.arguments, "permission": new["permission"]}
        revised.append(
            step.model_copy(
                update={
                    "operation": "code.adjust_permission",
                    "arguments": args,
                }
            )
        )
        for item in dispositions:
            if item.step_id == step.id:
                item.destination, item.reason = "transfer", "code.adjust_permission"
                item.actual = {
                    **item.actual,
                    "previous_permission": resource.facts["permission"],
                    "permission": new["permission"],
                }
    members = [
        r
        for r in snapshot.systems["code"].items
        if r.resource_type == "membership" and r.facts["repo_id"] == new["repo_id"]
    ]
    if not members:
        accounts = [r for r in snapshot.systems["code"].items if r.resource_type == "account"]
        if len(accounts) != 1:
            raise ApprovalError(409, "role_change_unique_code_account_required")
        expires = datetime.fromisoformat(binding["authorization_valid_until"])
        p = dict(
            snapshot_id=snapshot.id,
            person_id=row["person_id"],
            resource_id="membership:"
            + str(uuid5(NAMESPACE_URL, "caseflow:role:" + row["id"] + ":" + snapshot.id)),
            source_account_id=accounts[0].facts["external_id"],
            repo_id=new["repo_id"],
            department_id=new["department_id"],
            permission=new["permission"],
            expires_at=expires.isoformat(),
        )
        descriptor = await grant_descriptor(conn, row["tenant"], p, binding)
        p["expected_version"] = digest(descriptor)
        step = PlanStep(
            id="role_grant",
            operation="code.grant_member",
            arguments=p,
            depends_on=[s.id for s in revised],
            risk="high",
            reversibility="compensable",
            rollback="independently_approved_restore_only",
        )
        revised.append(step)
        from core.access_lifecycle.contracts import Disposition

        dispositions.append(
            Disposition(
                system="code",
                resource_id=p["resource_id"],
                discovery="confirmed_absent",
                destination="grant",
                reason=step.operation,
                step_id=step.id,
                actual={
                    "repo_id": new["repo_id"],
                    "permission": new["permission"],
                    "expires_at": p["expires_at"],
                },
            )
        )
    return Plan(steps=revised) if revised else None, binding


async def grant_descriptor(conn, tenant, p, bound):
    """Read just the target template's parent; this is no general inventory authority."""
    new = bound["templates"][1]
    if any(p[k] != new[k] for k in ("repo_id", "department_id", "permission")):
        raise ApprovalError(403, "role_change_grant_outside_template")
    if p["expires_at"] != bound.get("authorization_valid_until"):
        raise ApprovalError(403, "role_change_grant_term_changed")
    if datetime.fromisoformat(p["expires_at"]) <= datetime.now(UTC):
        raise ApprovalError(409, "role_change_grant_expired")
    from core.assets.accounts import qualified_account

    account = await qualified_account(
        conn, tenant, "code", p["source_account_id"], bound["templates"][0]["department_id"]
    )
    if account["person_id"] != p["person_id"]:
        raise ApprovalError(403, "role_change_grant_person_mismatch")
    if not account["identity"]["active"]:
        raise ApprovalError(409, "role_change_source_identity_inactive")
    parent = await (
        await conn.execute(
            "SELECT m.state->'repos'->%s AS value,v.version,v.generation,v.deleted "
            "FROM mockcorp_state m JOIN mockcorp_resource_versions v ON v.tenant=m.tenant "
            "AND v.collection='repos' AND v.resource_id=%s WHERE m.tenant=%s",
            (p["repo_id"], p["repo_id"], tenant),
        )
    ).fetchone()
    departments = await (
        await conn.execute(
            "SELECT department_id FROM org_systems WHERE tenant=%s AND kind='repo_id' "
            "AND resource_id=%s",
            (tenant, p["repo_id"]),
        )
    ).fetchall()
    existing = await (
        await conn.execute(
            "SELECT 1 FROM mockcorp_state m,LATERAL jsonb_each(m.state->'members') e "
            "WHERE m.tenant=%s AND (e.key=%s OR (e.value->>'repo_id'=%s AND "
            "e.value->>'user_id'=%s))",
            (tenant, p["resource_id"].split(":", 1)[1], p["repo_id"], account["identity_user_id"]),
        )
    ).fetchone()
    if (
        not parent
        or not parent["value"]
        or parent["deleted"]
        or departments != [{"department_id": new["department_id"]}]
        or existing
    ):
        raise ApprovalError(409, "role_change_grant_parent_or_membership_changed")
    metadata = await (
        await conn.execute(
            "SELECT data,version FROM mockcorp_asset_metadata WHERE tenant=%s "
            "AND system='code' AND resource_id=%s AND department_id=%s",
            (tenant, p["repo_id"], new["department_id"]),
        )
    ).fetchone()
    if not metadata or not metadata["data"].get("ownership_complete"):
        raise ApprovalError(409, "role_change_destination_owner_unconfirmed")
    owners = {}
    for owner in metadata["data"].get("owner_account_ids", []):
        qualified = await qualified_account(
            conn, tenant, "code", owner, new["department_id"], receiver=True
        )
        member = await (
            await conn.execute(
                "SELECT e.value,v.version,v.generation FROM mockcorp_state m "
                "CROSS JOIN LATERAL jsonb_each(m.state->'members') e "
                "JOIN mockcorp_resource_versions v ON v.tenant=m.tenant "
                "AND v.collection='members' AND v.resource_id=e.key AND NOT v.deleted "
                "WHERE m.tenant=%s AND e.value->>'repo_id'=%s AND e.value->>'user_id'=%s",
                (tenant, p["repo_id"], qualified["identity_user_id"]),
            )
        ).fetchall()
        if len(member) != 1:
            raise ApprovalError(409, "role_change_destination_owner_membership_changed")
        owners[owner] = {"account": dict(qualified), "membership": dict(member[0])}
    if not owners:
        raise ApprovalError(409, "role_change_destination_owner_unconfirmed")
    return {
        "parent": dict(parent),
        "template": new,
        "account": dict(account),
        "resource_id": p["resource_id"],
        "expires_at": p["expires_at"],
        "metadata": dict(metadata),
        "owners": owners,
    }


def record_grant(conn, tenant, call, p, key, effects, snapshot):
    """Same transaction as the supplier effect and its receipt, including lost responses."""
    from psycopg.types.json import Jsonb

    change = next((c for c in effects if c["collection"] == "members" and c["after"]), None)
    if not change:
        return
    doc = snapshot.get("lifecycle", {})
    expires = p.get("expires_at")
    if not expires and call.operation == "code.adjust_permission":
        expires = (doc.get("role_change_templates") or {}).get("authorization_valid_until")
    mid = change["id"]
    if not expires and doc.get("personnel_recovery"):
        prior = conn.execute(
            "SELECT g.expires_at FROM onboarding_temporary_grants g JOIN mockcorp_receipts r "
            "ON r.tenant=g.tenant AND r.key=g.source_receipt_key "
            "WHERE g.tenant=%s AND g.person_id=%s AND g.system='code' "
            "AND r.response->'result'->>'id'=%s AND r.response->'diff' @> %s "
            "ORDER BY g.id DESC LIMIT 1",
            (
                tenant,
                p["person_id"],
                mid,
                Jsonb([{"collection": "members", "id": mid, "after": change["after"]}]),
            ),
        ).fetchone()
        expires = prior[0] if prior else None
    if not expires:
        return
    rev = conn.execute(
        "SELECT generation,version,deleted FROM mockcorp_resource_versions WHERE "
        "tenant=%s AND collection='members' AND resource_id=%s",
        (tenant, mid),
    ).fetchone()
    bound = {
        "member_id": mid,
        "state": effects[0]["after"],
        "generation": rev[0],
        "version": rev[1],
        "deleted": rev[2],
    }
    conn.execute(
        "INSERT INTO "
        "onboarding_temporary_grants(tenant,request_id,person_id,system,resource_id,"
        "external_account_id,operation,step_id,source_receipt_key,authority_actor,"
        "policy_version,issued_at,expires_at,member_binding) "
        "VALUES(%s,%s,%s,'code',%s,%s,%s,%s,%s,%s,"
        "'caseflow.role_change.v1',now(),%s,%s) "
        "ON CONFLICT(request_id,step_id,source_receipt_key) DO NOTHING",
        (
            tenant,
            call.request_id,
            p["person_id"],
            change["after"]["repo_id"],
            p["source_account_id"],
            call.operation,
            call.step_id,
            key,
            call.approved_by,
            expires,
            Jsonb(bound),
        ),
    )
    if call.operation == "code.restore_asset":
        conn.execute(
            "UPDATE onboarding_temporary_grants g SET status='revoked' "
            "FROM mockcorp_receipts r WHERE g.tenant=%s AND g.person_id=%s "
            "AND g.system='code' AND g.tenant=r.tenant AND g.source_receipt_key=r.key "
            "AND r.response->'result'->>'id'=%s AND g.source_receipt_key!=%s AND g.status='active'",
            (tenant, p["person_id"], mid, key),
        )
    if call.operation == "code.grant_member":
        parent = conn.execute(
            "SELECT generation FROM mockcorp_resource_versions WHERE tenant=%s "
            "AND collection='repos' AND resource_id=%s AND NOT deleted",
            (tenant, p["repo_id"]),
        ).fetchone()
        conn.execute(
            "INSERT INTO personnel_resource_scopes(tenant,person_id,system,resource_id,"
            "department_id,generation,source_request_id) VALUES(%s,%s,'code',%s,%s,%s,%s) "
            "ON CONFLICT(tenant,person_id,system,resource_id) DO UPDATE SET "
            "department_id=EXCLUDED.department_id,generation=EXCLUDED.generation,"
            "source_request_id=EXCLUDED.source_request_id",
            (tenant, p["person_id"], p["repo_id"], p["department_id"], parent[0], call.request_id),
        )


async def verify(conn, row, expected, *, lock=False):
    actual = await templates(conn, row, lock=lock)
    if "authorization_valid_until" not in expected:
        actual.pop("authorization_valid_until", None)
    if "resources" not in expected:
        actual.pop("resources", None)
    if digest(actual) != digest(expected):
        raise ApprovalError(409, "role_change_template_changed")


async def complete(conn, row, execution):
    doc = execution["snapshot"]["lifecycle"]
    bound = doc.get("role_change_templates")
    if not bound or doc.get("undo_request_id"):
        return
    await verify(conn, row, bound)
    if not bound.get("temporary_access"):
        await retain_scopes(conn, row, execution)
        await set_role(conn, row, bound)
    await retire_revoked_grants(conn, row, [execution["id"], *doc.get("prior_requests", [])])


async def retire_revoked_grants(conn, row, request_ids):
    await conn.execute(
        "UPDATE onboarding_temporary_grants g SET status='revoked' "
        "FROM mockcorp_receipts r,mockcorp_asset_effects e "
        "WHERE g.tenant=%s AND g.person_id=%s AND g.status='active' AND g.system='code' "
        "AND r.tenant=g.tenant AND r.key=g.source_receipt_key AND e.tenant=g.tenant "
        "AND e.request_id=ANY(%s) "
        "AND e.operation IN ('code.revoke_member','code.adjust_permission') "
        "AND e.receipt_key!=g.source_receipt_key "
        "AND e.resource_id='membership:'||(r.response->'result'->>'id')",
        (row["tenant"], row["person_id"], request_ids),
    )


async def retain_scopes(conn, row, execution):
    """Keep only parents actually present in the approved complete inventory."""
    snap = await (
        await conn.execute(
            "SELECT result FROM asset_inventory_snapshots WHERE id=%s AND tenant=%s",
            (execution["snapshot"]["lifecycle"]["snapshot_id"], row["tenant"]),
        )
    ).fetchone()
    state = (
        await (
            await conn.execute("SELECT state FROM mockcorp_state WHERE tenant=%s", (row["tenant"],))
        ).fetchone()
    )["state"]
    await conn.execute(
        "DELETE FROM personnel_resource_scopes WHERE tenant=%s AND person_id=%s",
        (row["tenant"], row["person_id"]),
    )
    for system, inventory in snap["result"]["systems"].items():
        if system == "identity":
            continue
        accounts = await (
            await conn.execute(
                "SELECT a.external_id,a.identity_user_id FROM mockcorp_accounts a "
                "JOIN asset_account_links l USING(tenant,system,external_id) "
                "WHERE a.tenant=%s AND a.system=%s AND l.person_id=%s AND l.status='confirmed'",
                (row["tenant"], system, row["person_id"]),
            )
        ).fetchall()
        users = {a["identity_user_id"] for a in accounts}
        parents = set()
        for resource in inventory["items"]:
            kind = resource["resource_type"]
            facts = resource["facts"]
            if kind == "membership":
                parents.add(("repos", facts["repo_id"]))
            elif kind == "repository":
                parents.add(("repos", facts["id"]))
            elif kind == "ticket":
                parents.add(("projects", facts["project_id"]))
            elif kind == "user_binding":
                parents.add(("orders", facts["order_id"]))
        for collection, rid in parents:
            if collection == "repos":
                meta = await (
                    await conn.execute(
                        "SELECT data FROM mockcorp_asset_metadata "
                        "WHERE tenant=%s AND system='code' AND resource_id=%s",
                        (row["tenant"], rid),
                    )
                ).fetchone()
                still_used = any(
                    m["repo_id"] == rid and m["user_id"] in users for m in state["members"].values()
                ) or bool(
                    meta
                    and {a["external_id"] for a in accounts}
                    & set(meta["data"].get("owner_account_ids", []))
                )
            elif collection == "projects":
                still_used = any(
                    t["project_id"] == rid and t.get("assignee_id") in users
                    for t in state["tickets"].values()
                )
            else:
                still_used = any(
                    s["order_id"] == rid and s["user_id"] in users and s["active"]
                    for s in state["seats"].values()
                )
            if not still_used:
                continue
            rev = await (
                await conn.execute(
                    "SELECT generation FROM mockcorp_resource_versions WHERE "
                    "tenant=%s AND collection=%s AND resource_id=%s AND NOT deleted",
                    (row["tenant"], collection, rid),
                )
            ).fetchone()
            dept = await (
                await conn.execute(
                    "SELECT department_id FROM org_systems WHERE tenant=%s AND "
                    "resource_id=%s AND kind=%s"
                    if system != "money"
                    else "SELECT department_id FROM mockcorp_asset_metadata "
                    "WHERE tenant=%s AND resource_id=%s AND system=%s",
                    (
                        row["tenant"],
                        rid,
                        "repo_id"
                        if system == "code"
                        else "project_id"
                        if system == "ticket"
                        else "money",
                    ),
                )
            ).fetchall()
            if rev and len(dept) == 1:
                await conn.execute(
                    "INSERT INTO "
                    "personnel_resource_scopes(tenant,person_id,system,resource_id,"
                    "department_id,generation,source_request_id) VALUES(%s,%s,%s,%s,%s,%s,%s) "
                    "ON CONFLICT(tenant,person_id,system,resource_id) DO UPDATE SET "
                    "department_id=EXCLUDED.department_id,generation=EXCLUDED.generation,"
                    "source_request_id=EXCLUDED.source_request_id",
                    (
                        row["tenant"],
                        row["person_id"],
                        system,
                        rid,
                        dept[0]["department_id"],
                        rev["generation"],
                        execution["id"],
                    ),
                )


async def set_role(conn, row, bound):
    old, new = bound["templates"]
    if old["department_id"] != new["department_id"]:
        directory = bound.get("directory") or {}
        current = await (
            await conn.execute(
                "SELECT version FROM org_versions WHERE tenant=%s",
                (row["tenant"],),
            )
        ).fetchone()
        manager = await (
            await conn.execute(
                "SELECT id FROM org_members WHERE tenant=%s AND id=%s AND department_id=%s "
                "AND active AND is_lead",
                (row["tenant"], directory.get("manager_id"), new["department_id"]),
            )
        ).fetchone()
        if not current or current["version"] != directory.get("version") or not manager:
            raise ApprovalError(409, "role_change_destination_directory_changed")
    cursor = await conn.execute(
        "UPDATE hr_personnel_records SET job_role=%s,version=version+1,updated_at=now() "
        "WHERE tenant=%s AND person_id=%s AND version=%s RETURNING person_id",
        (row["facts"]["target_job_role"], row["tenant"], row["person_id"], bound["hr_version"]),
    )
    if not await cursor.fetchone():
        raise ApprovalError(409, "role_change_hr_record_changed")
    if old["department_id"] != new["department_id"]:
        moved = await conn.execute(
            "UPDATE org_members SET department_id=%s,manager_id=%s "
            "WHERE tenant=%s AND id=%s AND department_id=%s AND active",
            (
                new["department_id"],
                bound["directory"]["manager_id"],
                row["tenant"],
                row["person_id"],
                old["department_id"],
            ),
        )
        if moved.rowcount != 1:
            raise ApprovalError(409, "role_change_directory_record_changed")
        await conn.execute(
            "UPDATE org_versions SET version=version+1 WHERE tenant=%s",
            (row["tenant"],),
        )
    # Keep both the account directory column and its declared business fact in
    # sync, including same-department role changes that add a new resource.
    await conn.execute(
        "UPDATE mockcorp_accounts a SET department_id=%s,"
        "data=jsonb_set(a.data,'{department_id}',to_jsonb(%s::text),true),"
        "version=a.version+1,updated_at=now() "
        "FROM asset_account_links l WHERE a.tenant=%s AND l.tenant=a.tenant "
        "AND l.system=a.system AND l.external_id=a.external_id AND l.person_id=%s "
        "AND l.status='confirmed' AND a.department_id=%s",
        (
            new["department_id"],
            new["department_id"],
            row["tenant"],
            row["person_id"],
            new["department_id"]
            if old["department_id"] == new["department_id"]
            else old["department_id"],
        ),
    )


async def prepare_without_effects(conn, row, snapshot, subject):
    bound = await templates(conn, row)
    projection_receipts = []
    if row.get("parent_execution_id"):
        projection_receipts = await projection_sources(conn, row, bound)
    elif any(
        bound["templates"][0][k] != bound["templates"][1][k]
        for k in ("repo_id", "project_id", "permission")
    ):
        raise ApprovalError(409, "role_change_new_resource_requires_separate_authorization")
    return {
        "snapshot_id": snapshot.id,
        "coordinator": subject.id,
        "required_recipients": [],
        "recipients": [],
        "additions": [],
        "issues": [],
        "no_external_effects": True,
        "projection_receipts": projection_receipts,
        "role_change_templates": bound,
        "checklist": [
            {
                "system": system,
                "resource_id": r.id,
                "destination": "retain",
                "reason": "preexisting_or_common_permission",
                "responsible_person": row["hr_confirmation"]["actor"],
                "refund_confirmed": False,
            }
            for system, inventory in snapshot.systems.items()
            for r in inventory.items
        ],
    }


async def complete_without_effects(conn, row, snapshot):
    """Commit a reviewed HR-only difference, under the supplier/directory tenant lock."""
    prep = row["preparation"]
    bound = prep["role_change_templates"]
    await verify(conn, row, bound, lock=True)
    old, new = bound["templates"]
    if (
        not row.get("parent_execution_id") and old["permission"] != new["permission"]
    ) or not snapshot.complete:
        raise ApprovalError(409, "role_change_common_resources_changed")
    if (
        row.get("parent_execution_id")
        and await projection_sources(conn, row, bound) != prep["projection_receipts"]
    ):
        raise ApprovalError(409, "role_change_projection_receipts_changed")
    users = [
        item.facts["identity_user_id"]
        for item in snapshot.systems["code"].items
        if item.resource_type == "account"
    ]
    members = await (
        await conn.execute(
            "SELECT e.key,e.value,COALESCE(v.version,0) AS version "
            "FROM mockcorp_state m CROSS JOIN LATERAL jsonb_each(m.state->'members') e "
            "LEFT JOIN mockcorp_resource_versions v ON v.tenant=m.tenant "
            "AND v.collection='members' AND v.resource_id=e.key WHERE m.tenant=%s "
            "AND e.value->>'repo_id'=%s AND e.value->>'user_id'=ANY(%s)",
            (row["tenant"], new["repo_id"], users),
        )
    ).fetchall()
    actual = {"membership:" + m["key"]: digest([m["version"], m["value"]]) for m in members}
    expected = {
        r.id: r.version
        for r in snapshot.systems["code"].items
        if r.resource_type == "membership" and r.facts["repo_id"] == new["repo_id"]
    }
    if not expected or actual != expected:
        raise ApprovalError(409, "role_change_common_resources_changed")
    if any(m["value"]["permission"] != new["permission"] for m in members):
        raise ApprovalError(409, "role_change_common_resources_changed")
    if row.get("parent_execution_id"):
        await retain_scopes(
            conn,
            row,
            {
                "id": row["parent_execution_id"],
                "snapshot": {"lifecycle": {"snapshot_id": snapshot.id}},
            },
        )
    await set_role(conn, row, bound)
    if row.get("parent_execution_id"):
        source = await (
            await conn.execute(
                "SELECT snapshot FROM approval_requests WHERE id=%s AND tenant=%s",
                (row["parent_execution_id"], row["tenant"]),
            )
        ).fetchone()
        ids = [
            row["parent_execution_id"],
            *source["snapshot"]["lifecycle"].get("prior_requests", []),
        ]
        await retire_revoked_grants(conn, row, ids)
        await conn.execute(
            "UPDATE access_lifecycle_fences SET active=false WHERE tenant=%s "
            "AND subject_id=%s AND request_id=ANY(%s)",
            (row["tenant"], row["person_id"], ids),
        )


async def projection_sources(conn, row, bound):
    """A stopped transfer may finish facts only after its original effects are proven."""
    from core.access_lifecycle.undo import preflight
    from core.assets.evidence import parent_instances

    source = await (
        await conn.execute(
            "SELECT * FROM approval_requests WHERE tenant=%s AND id=%s",
            (row["tenant"], row["parent_execution_id"]),
        )
    ).fetchone()
    if not source or source["status"] not in {"blocked", "cancelled", "expired", "rejected"}:
        raise ApprovalError(409, "lifecycle_replan_requires_stopped_source")
    ids = [source["id"], *source["snapshot"]["lifecycle"].get("prior_requests", [])]
    effects = await (
        await conn.execute(
            "SELECT * FROM mockcorp_asset_effects WHERE tenant=%s AND request_id=ANY(%s) "
            "ORDER BY receipt_key",
            (row["tenant"], ids),
        )
    ).fetchall()
    journals = await (
        await conn.execute("SELECT journal FROM execution_runs WHERE request_id=ANY(%s)", (ids,))
    ).fetchall()
    keys = {e["receipt_key"] for e in effects}
    if any(
        e.get("outcome_unknown") and e.get("key") not in keys
        for j in journals
        for e in j["journal"].get("steps", [])
    ):
        raise ApprovalError(409, "lifecycle_unknown_result_requires_reconciliation")
    new = bound["templates"][1]
    granted = False
    for effect in effects:
        if not effect["parent_bindings"] or any(
            parent not in parent_instances(bound["resources"])
            for parent in effect["parent_bindings"]
        ):
            raise ApprovalError(409, "role_change_projection_parent_instance_changed")
        if effect["person_id"] != row["person_id"] or await preflight(
            conn, row["tenant"], effect, check_capacity=False
        ):
            raise ApprovalError(409, "lifecycle_previous_effect_changed_manual_repair")
        if effect["operation"] == "code.grant_member":
            granted |= any(
                c["collection"] == "members"
                and c["after"]
                and c["after"]["repo_id"] == new["repo_id"]
                and c["after"]["permission"] == new["permission"]
                for c in effect["changes"]
            )
    if not granted:
        raise ApprovalError(409, "role_change_projection_grant_receipt_required")
    return [{"receipt_key": e["receipt_key"], "after_version": e["after_version"]} for e in effects]
