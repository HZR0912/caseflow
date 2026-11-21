"""Checks performed inside the supplier's conditional local write transaction."""

from datetime import UTC, datetime

from psycopg.rows import dict_row

from core.assets.contracts import SYSTEMS
from core.tools.grant import GrantError


async def restoration_policy(conn, tenant, effect):
    from psycopg.types.json import Jsonb

    source = await (
        await conn.execute(
            "SELECT snapshot,status FROM approval_requests WHERE id=%s AND tenant=%s",
            (effect["request_id"], tenant),
        )
    ).fetchone()
    doc = source["snapshot"].get("lifecycle") if source else None
    if not doc:
        return
    if doc.get("personnel"):
        intake = await (
            await conn.execute(
                "SELECT version,preparation FROM personnel_requests WHERE id=%s AND tenant=%s",
                (doc["personnel"]["id"], tenant),
            )
        ).fetchone()
        if (
            source["status"] not in {"blocked", "cancelled", "expired", "rejected"}
            or not intake
            or intake["version"] != doc["personnel"]["version"]
            or ((intake["preparation"] or {}).get("manager_review") or {}).get("failure_policy")
            != "manual_receipt_bound_restore_preserve_common"
        ):
            raise GrantError(409, "personnel_restore_policy_or_source_changed")
    case = await (
        await conn.execute(
            "SELECT facts,version FROM access_lifecycle_cases WHERE tenant=%s AND id=%s",
            (tenant, doc["case_id"]),
        )
    ).fetchone()
    facts = case["facts"] if case else {}
    if (
        not case
        or case["version"] != doc["version"]
        or facts.get("formally_exited")
        or facts.get("mode") in {"offboarding", "expiry", "onboarding_rollback"}
        or (
            facts.get("authorization_valid_until")
            and datetime.fromisoformat(facts["authorization_valid_until"].replace("Z", "+00:00"))
            <= datetime.now(UTC)
        )
    ):
        raise GrantError(409, "lifecycle_restore_not_authorized")
    # A past successful revoke does not extend the permission's original term.
    if facts.get("mode") == "role_change":
        for change in effect["changes"]:
            if change["collection"] != "members" or not change["before"]:
                continue
            grants = await (
                await conn.execute(
                    "SELECT g.status,g.expires_at FROM onboarding_temporary_grants g "
                    "JOIN mockcorp_receipts r ON r.tenant=g.tenant AND r.key=g.source_receipt_key "
                    "WHERE g.tenant=%s AND g.person_id=%s AND g.system='code' "
                    "AND r.response->'result'->>'id'=%s AND r.response->'diff' @> %s "
                    "AND g.source_receipt_key!=%s ORDER BY g.id DESC LIMIT 1 FOR SHARE OF g",
                    (
                        tenant,
                        effect["person_id"],
                        change["id"],
                        Jsonb(
                            [
                                {
                                    "collection": "members",
                                    "id": change["id"],
                                    "after": change["before"],
                                }
                            ]
                        ),
                        effect["receipt_key"],
                    ),
                )
            ).fetchall()
            if any(g["status"] != "active" or g["expires_at"] <= datetime.now(UTC) for g in grants):
                raise GrantError(409, "role_change_restore_original_authorization_expired")
        hr = await (
            await conn.execute(
                "SELECT status,employment_end FROM hr_personnel_records WHERE "
                "tenant=%s AND person_id=%s",
                (tenant, effect["person_id"]),
            )
        ).fetchone()
        if (not hr and doc.get("personnel")) or (
            hr and (hr["status"] != "confirmed" or hr["employment_end"] < datetime.now(UTC).date())
        ):
            raise GrantError(409, "role_change_restore_employment_expired")


def check(conn, state, tenant, request_id, operation, scope, p):
    from apps.mockcorp.asset_operations import account, revision
    from apps.mockcorp.domain import BusinessError
    from apps.mockcorp.inventory import project

    row = conn.execute(
        "SELECT snapshot FROM approval_requests WHERE tenant=%s AND id=%s", (tenant, request_id)
    ).fetchone()
    doc = row[0].get("lifecycle") if row else None
    if not doc:
        fenced = conn.execute(
            "SELECT 1 FROM access_lifecycle_fences WHERE tenant=%s AND subject_id=%s AND active",
            (tenant, scope.person_id),
        ).fetchone()
        if fenced:
            raise BusinessError(409, "lifecycle_execution_isolated")
        return
    from core.access_lifecycle.expiry import provider_check

    provider_check(conn, tenant, doc, operation, p)
    if doc.get("personnel") and doc.get("role_change_templates"):
        import asyncio
        import json

        from core.access_lifecycle.role_change import verify
        from core.errors import ApprovalError
        from core.tools.provider_auth import _ReadConnection

        reader = _ReadConnection(conn)
        personnel_row = (
            conn.cursor(row_factory=dict_row)
            .execute(
                "SELECT * FROM personnel_requests WHERE id=%s AND tenant=%s",
                (doc["personnel"]["id"], tenant),
            )
            .fetchone()
        )
        try:
            asyncio.run(verify(reader, personnel_row, doc["role_change_templates"], lock=True))
        except ApprovalError as exc:
            raise BusinessError(exc.status, exc.detail) from exc
        if operation not in {
            "code.adjust_permission",
            "code.grant_member",
            "code.transfer_owner",
            "ticket.transfer_assignee",
            "code.revoke_member",
        }:
            raise BusinessError(409, "role_change_unsupported_difference")
        if operation in {"code.adjust_permission", "code.grant_member"}:
            mid = p["resource_id"].split(":", 1)[1]
            before = state["members"].get(mid)
            if operation == "code.grant_member":
                from core.access_lifecycle.role_change import grant_descriptor
                from core.tools.preview_auth import digest

                try:
                    descriptor = asyncio.run(
                        grant_descriptor(reader, tenant, p, doc["role_change_templates"])
                    )
                except (ApprovalError, GrantError) as exc:
                    raise BusinessError(exc.status, exc.detail) from exc
                if digest(descriptor) != p["expected_version"]:
                    raise BusinessError(409, "role_change_grant_parent_changed")
                uid = descriptor["account"]["identity_user_id"]
                after = {
                    "id": mid,
                    "repo_id": p["repo_id"],
                    "user_id": uid,
                    "permission": p["permission"],
                }
            else:
                after = {**before, "permission": p["permission"]} if before else None
            conn.execute(
                "SELECT set_config('caseflow.lifecycle_member',%s,true)",
                (
                    json.dumps(
                        {
                            "request_id": request_id,
                            "member_id": mid,
                            "before": before,
                            "after": after,
                        }
                    ),
                ),
            )
    if operation.endswith("restore_asset"):
        # Only a separately approved, receipt-bound Undo can cross the grant fence.
        if not doc.get("undo_request_id") or p["source_request_id"] not in {
            doc["undo_request_id"],
            *doc.get("prior_requests", []),
        }:
            raise BusinessError(409, "lifecycle_undo_binding_invalid")
        conn.execute("SELECT set_config('caseflow.lifecycle_restore',%s,true)", (request_id,))
        return
    keys, observed = set(), {}
    for system in SYSTEMS:
        items, unknown = project(conn, scope, system, datetime.now(UTC))
        if unknown or scope.systems[system].mapping_status not in {"confirmed", "confirmed_none"}:
            raise BusinessError(409, "lifecycle_inventory_became_unknown")
        for item in items:
            keys.add(system + "/" + item.id)
            observed[system + "/" + item.id] = item
    if keys - set(doc["inventory_keys"]):
        raise BusinessError(409, "lifecycle_new_resources_replan_required")
    effects = conn.execute(
        "SELECT changes FROM mockcorp_asset_effects WHERE tenant=%s AND request_id=ANY(%s) "
        "AND operation IN ('code.transfer_owner','ticket.transfer_assignee')",
        (tenant, [request_id, *doc.get("prior_requests", [])]),
    ).fetchall()
    for (changes,) in effects:
        for c in changes:
            if c["collection"] == "metadata":
                row = conn.execute(
                    "SELECT data FROM mockcorp_asset_metadata WHERE tenant=%s "
                    "AND system=%s AND resource_id=%s",
                    (tenant, c["system"], c["id"]),
                ).fetchone()
                actual = row[0] if row else None
            else:
                actual = state[c["collection"]].get(c["id"])
            if actual != c["after"] or revision(conn, tenant, c) != c["after_revision"]:
                raise BusinessError(409, "lifecycle_handover_changed_manual_repair")
            if c["collection"] == "metadata":
                for owner in c["after"].get("owner_account_ids", []):
                    account(conn, state, tenant, "code", owner, scope.department_id, receiver=True)
            elif c["collection"] == "tickets":
                receivers = conn.execute(
                    "SELECT external_id FROM mockcorp_accounts WHERE tenant=%s AND system='ticket' "
                    "AND identity_user_id=%s",
                    (tenant, c["after"]["assignee_id"]),
                ).fetchall()
                if len(receivers) != 1:
                    raise BusinessError(409, "lifecycle_recipient_binding_changed")
                account(
                    conn,
                    state,
                    tenant,
                    "ticket",
                    receivers[0][0],
                    scope.department_id,
                    receiver=True,
                )
    # Do not disable an identity while related entitlements/responsibilities remain.
    if operation == "identity.soft_disable":
        for key, item in observed.items():
            f = item.facts
            if (
                item.protected
                or item.unknown_reasons
                or item.resource_type == "membership"
                or (item.resource_type == "user_binding" and f.get("active"))
                or (item.resource_type == "ticket" and f.get("unfinished"))
                or (
                    item.resource_type == "repository"
                    and set(f.get("owner_account_ids", []))
                    & {a["external_id"] for a in scope.systems["code"].accounts}
                )
            ):
                raise BusinessError(409, "lifecycle_disable_has_residual_assets:" + key)


def allow_departed(conn, tenant, request_id):
    row = conn.execute(
        "SELECT snapshot FROM approval_requests WHERE tenant=%s AND id=%s", (tenant, request_id)
    ).fetchone()
    doc = row[0].get("lifecycle", {}) if row else {}
    return doc.get("mode") == "offboarding" and not doc.get("undo_request_id")


def guard_changes(conn, tenant, original, following):
    """Friendly domain error for all existing granting/compensation entry points.

    The DB trigger is a second barrier for SQL writers. Neither is a claim about
    systems operated outside this project.
    """
    from apps.mockcorp.domain import BusinessError

    fences = conn.execute(
        "SELECT request_id,user_ids FROM access_lifecycle_fences WHERE tenant=%s AND active",
        (tenant,),
    ).fetchall()
    bypass = conn.execute("SELECT current_setting('caseflow.lifecycle_restore',true)").fetchone()[0]
    bounded = conn.execute(
        "SELECT COALESCE(NULLIF(current_setting('caseflow.lifecycle_member',true),''),'{}')::jsonb"
    ).fetchone()[0]
    for request, ids in fences:
        if bypass == request:
            continue
        for collection in ("users", "mailboxes", "members", "seats", "tickets"):
            for rid, value in following[collection].items():
                uid = (
                    rid
                    if collection == "users"
                    else value.get("assignee_id" if collection == "tickets" else "user_id")
                )
                if uid not in ids:
                    continue
                before = original[collection].get(rid)
                if (
                    collection == "members"
                    and bounded.get("request_id") == request
                    and bounded.get("member_id") == rid
                    and bounded.get("before") == before
                    and bounded.get("after") == value
                ):
                    continue
                granted = (
                    (
                        collection in {"users", "mailboxes", "seats"}
                        and value.get("active")
                        and (
                            not before
                            or not before.get("active")
                            or before.get("user_id") != value.get("user_id")
                        )
                    )
                    or (collection == "members" and before != value)
                    or (
                        collection == "tickets"
                        and value.get("status") == "open"
                        and (
                            not before
                            or before.get("assignee_id") != uid
                            or before.get("status") != "open"
                        )
                    )
                )
                if granted:
                    raise BusinessError(409, "lifecycle_grant_fenced")
