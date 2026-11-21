"""Receipt-backed identities, shared by preparation and independent supplier checks."""

from core.assets.accounts import identity_binding, qualified_account
from core.assets.operations import ASSET_SCHEMAS
from core.tools.grant import GrantError
from core.tools.preview_auth import digest


def references(changes, *, before_only=False):
    """Return explicit external accounts and Identity IDs from actual effects."""
    accounts, users = set(), set()
    for change in changes:
        collection = change["collection"]
        if collection == "accounts":
            accounts.add(change["id"])
        for value in (change["before"],) if before_only else (change["before"], change["after"]):
            if value is None:
                continue
            if collection == "metadata":
                accounts.update(value.get("owner_account_ids", []))
            elif collection in {"members", "mailboxes"} or (
                collection == "seats" and value["active"]
            ):
                users.add(value["user_id"])
            elif collection == "tickets" and value.get("assignee_id"):
                users.add(value["assignee_id"])
            elif collection == "users":
                users.add(change["id"])
    return accounts, users


def affected_parents(system, changes):
    """Parent resources actually affected, derived only from committed effects.

    The client-supplied resource_id is never trusted for this: a receipt proves
    what changed, and the containing repository/project/order is what must still
    be inside the caller's current scope.
    """
    parents = set()
    for change in changes:
        collection = change["collection"]
        before = change.get("before") or {}
        after = change.get("after") or {}
        if system == "code":
            if collection == "members":
                for value in (before, after):
                    if value:
                        if not value.get("repo_id"):
                            raise GrantError(409, "asset_restore_parent_resource_unknown")
                        parents.add(("repos", value["repo_id"]))
            elif collection == "metadata":
                parents.add(("repos", change["id"]))
        elif system == "ticket":
            if collection == "tickets":
                for value in (before, after):
                    if value:
                        if not value.get("project_id"):
                            raise GrantError(409, "asset_restore_parent_resource_unknown")
                        parents.add(("projects", value["project_id"]))
        elif system == "money":
            if collection == "seats":
                for value in (before, after):
                    if value:
                        if not value.get("order_id"):
                            raise GrantError(409, "asset_restore_parent_resource_unknown")
                        parents.add(("orders", value["order_id"]))
        elif system == "identity":
            if collection in {"users", "accounts"}:
                parents.add(("users", change["id"]))
            elif collection == "mailboxes":
                user = before.get("user_id") or after.get("user_id")
                if user:
                    parents.add(("users", user))
    if not parents:
        raise GrantError(409, "asset_restore_parent_resource_unknown")
    return sorted(parents)


async def _scalar(conn, query, params):
    return await (await conn.execute(query, params)).fetchone()


async def current_parent_bindings(
    conn, tenant, system, changes, department, resource_ids=None, *, person_id=None
):
    """Prove every affected parent resource exists and is in `department` now.

    Returns stable bindings (no in-scope flag) so the same digest can be
    recomputed at preparation, stage authorization and supplier execution.
    A deleted member may be restored from a receipt, but its repository/project/
    order must still exist and still belong to the authorized department.
    """
    bindings = []
    for collection, resource_id in affected_parents(system, changes):
        if not resource_id:
            raise GrantError(409, "asset_restore_parent_resource_unknown")
        exists = await _scalar(
            conn,
            "SELECT 1 AS present FROM mockcorp_state "
            "WHERE tenant=%s AND state->%s::text ? %s::text",
            (tenant, collection, resource_id),
        )
        if not exists:
            raise GrantError(409, "asset_restore_parent_resource_missing")
        revision = await _scalar(
            conn,
            "SELECT version,deleted,generation FROM mockcorp_resource_versions WHERE tenant=%s "
            "AND collection=%s AND resource_id=%s",
            (tenant, collection, resource_id),
        )
        if not revision or revision["version"] < 1 or revision["deleted"]:
            raise GrantError(409, "asset_restore_parent_version_unproven")
        if system == "identity":
            account = await _scalar(
                conn,
                "SELECT department_id FROM mockcorp_accounts WHERE tenant=%s "
                "AND system='identity' AND identity_user_id=%s AND department_id=%s "
                "LIMIT 1 FOR SHARE",
                (tenant, resource_id, department),
            )
            if not account:
                raise GrantError(403, "asset_restore_parent_out_of_scope")
            actual_department = account["department_id"]
        else:
            if system in {"code", "ticket"}:
                kind = "repo_id" if system == "code" else "project_id"
                rows = await (
                    await conn.execute(
                        "SELECT department_id FROM org_systems WHERE tenant=%s AND kind=%s "
                        "AND resource_id=%s FOR SHARE",
                        (tenant, kind, resource_id),
                    )
                ).fetchall()
            else:  # money licenses are classified by their order metadata
                rows = await (
                    await conn.execute(
                        "SELECT department_id FROM mockcorp_asset_metadata WHERE tenant=%s "
                        "AND system='money' AND resource_id=%s FOR SHARE",
                        (tenant, resource_id),
                    )
                ).fetchall()
            if len(rows) != 1:
                raise GrantError(409, "asset_restore_parent_resource_ambiguous")
            row = rows[0]
            actual_department = row["department_id"]
            if resource_ids is not None and resource_id not in resource_ids:
                raise GrantError(403, "asset_restore_parent_out_of_scope")
        if actual_department != department:
            from core.access_lifecycle.scopes import PROVEN_SCOPE

            retained = None
            if person_id and resource_ids is not None and resource_id in resource_ids:
                retained = await _scalar(
                    conn,
                    "SELECT 1 FROM personnel_resource_scopes s JOIN approval_requests a "
                    "ON a.tenant=s.tenant AND a.id=s.source_request_id "
                    "WHERE s.tenant=%s AND s.person_id=%s AND s.system=%s "
                    "AND s.resource_id=%s AND s.department_id=%s AND s.generation=%s "
                    "AND " + PROVEN_SCOPE,
                    (
                        tenant,
                        person_id,
                        system,
                        resource_id,
                        actual_department,
                        revision["generation"],
                    ),
                )
            if not retained:
                raise GrantError(403, "asset_restore_parent_out_of_scope")
        binding = {
            "system": system,
            "collection": collection,
            "resource_id": resource_id,
            "department_id": actual_department,
            "generation": revision["generation"],
        }
        # Identity parents *are* the disabled object: its content revision is
        # already bound by object_bindings/after_revision, and the supplier's
        # conditional write must report the ABA conflict itself. Binding that
        # revision here would pre-empt it with a coarser stage-level refusal.
        if system != "identity":
            binding["revision"] = revision["version"]
            binding["deleted"] = False
        binding["digest"] = digest(binding)
        bindings.append(binding)
    return bindings


def parent_instances(scope):
    """Historical identity is separate from present scope and mutable revisions."""
    return [
        {k: item[k] for k in ("system", "collection", "resource_id", "generation")}
        for item in scope
    ]


async def capture_bindings(conn, tenant, system, department, p, changes, *, allow_departed=False):
    accounts, users = references(changes)
    accounts.add(p["source_account_id"])
    if "receiver_account_id" in p:
        accounts.add(p["receiver_account_id"])
    for uid in users:
        rows = await (
            await conn.execute(
                "SELECT external_id FROM mockcorp_accounts WHERE tenant=%s AND system=%s "
                "AND identity_user_id=%s AND department_id=%s",
                (tenant, system, uid, department),
            )
        ).fetchall()
        if len(rows) != 1:
            raise GrantError(409, "asset_effect_account_binding_ambiguous")
        accounts.add(rows[0]["external_id"])
    result = []
    for external_id in sorted(accounts):
        row = await qualified_account(
            conn,
            tenant,
            system,
            external_id,
            department,
            allow_departed=allow_departed and external_id == p["source_account_id"],
        )
        result.append(identity_binding(external_id, row))
    return result


async def successful_effect(conn, cipher, tenant, key):
    """A committed effect must also match the original encrypted step and cf7 key."""
    from core.tools.execution import idempotency_key

    effect = await (
        await conn.execute(
            "SELECT e.*,r.fingerprint,r.status_code,r.response,a.execution_payload,a.snapshot,"
            "a.plan_hash FROM mockcorp_asset_effects e JOIN mockcorp_receipts r "
            "ON r.tenant=e.tenant AND r.key=e.receipt_key JOIN approval_requests a "
            "ON a.tenant=e.tenant AND a.id=e.request_id WHERE e.tenant=%s AND e.receipt_key=%s",
            (tenant, key),
        )
    ).fetchone()
    if not effect:
        raise GrantError(409, "asset_restore_source_mismatch")
    try:
        plan = cipher.open(effect["execution_payload"], tenant, effect["request_id"])
        step = next(
            s
            for s in plan.steps
            if idempotency_key(
                tenant,
                effect["request_id"],
                effect["plan_hash"],
                s,
                s.model_dump(mode="json")["arguments"],
            )
            == key
        )
        p = ASSET_SCHEMAS[step.operation].model_validate(step.arguments).model_dump(mode="json")
        reply = effect["response"]
        if (
            step.operation != effect["operation"]
            or p["resource_id"] != effect["resource_id"]
            or p["person_id"] != effect["person_id"]
            or step.operation.split(".")[0] != effect["system"]
            or not 200 <= effect["status_code"] < 300
            or reply.get("operation") != step.operation
            or reply.get("dry_run") is not False
            or reply.get("diff") != effect["changes"]
            or not effect["changes"]
            or digest(effect["changes"]) != effect["after_version"]
            or reply.get("result", {}).get("version") != effect["after_version"]
            or digest({"operation": step.operation, "payload": p}) != effect["fingerprint"]
            or digest(effect["snapshot"]) != effect["plan_hash"]
            or digest(plan.model_dump(mode="json", exclude_unset=True))
            != effect["snapshot"]["execution_plan_hash"]
            or reply.get("object_bindings") != effect["object_bindings"]
            or reply.get("parent_bindings") != effect["parent_bindings"]
        ):
            raise ValueError("receipt_mismatch")
    except (ValueError, KeyError, TypeError, StopIteration) as exc:
        raise GrantError(409, "asset_restore_source_mismatch") from exc
    return effect, p


async def legacy_bindings(conn, tenant, effect, original):
    """Read old evidence without rewriting it; ambiguity requires manual review."""
    row = await (
        await conn.execute(
            "SELECT scope FROM asset_inventory_snapshots WHERE tenant=%s AND id=%s",
            (tenant, original["snapshot_id"]),
        )
    ).fetchone()
    if not row or row["scope"]["person_id"] != effect["person_id"]:
        raise GrantError(409, "asset_restore_legacy_binding_unavailable")
    scope, system = row["scope"], effect["system"]
    known = {
        a["external_id"]: {
            **{
                k: a[k]
                for k in ("external_id", "identity_user_id", "department_id", "link_version")
            },
            "person_id": scope["person_id"],
        }
        for a in scope["systems"][system]["accounts"]
    }
    # A legacy receiver's frozen digest must still prove the same mapping.
    receiver = original.get("receiver_account_id")
    if receiver and receiver not in known:
        current = await (
            await conn.execute(
                "SELECT a.identity_user_id,a.data,a.version,(SELECT jsonb_agg("
                "jsonb_build_array(l.person_id,l.status,l.version) ORDER BY l.person_id) "
                "FROM asset_account_links l WHERE l.tenant=a.tenant AND l.system=a.system "
                "AND l.external_id=a.external_id AND l.status!='retired') AS claims "
                "FROM mockcorp_accounts a WHERE a.tenant=%s AND a.system=%s AND a.external_id=%s",
                (tenant, system, receiver),
            )
        ).fetchone()
        if not current or digest(dict(current)) != original.get("receiver_version"):
            raise GrantError(409, "asset_restore_legacy_binding_unavailable")
        qualified = await qualified_account(conn, tenant, system, receiver, scope["department_id"])
        known[receiver] = identity_binding(receiver, qualified)
    accounts, users = references(effect["changes"])
    accounts.add(original["source_account_id"])
    if receiver:
        accounts.add(receiver)
    for uid in users:
        matches = [a for a in known.values() if a["identity_user_id"] == uid]
        if len(matches) != 1:
            raise GrantError(409, "asset_restore_legacy_binding_unavailable")
        accounts.add(matches[0]["external_id"])
    if not accounts <= known.keys():
        raise GrantError(409, "asset_restore_legacy_binding_unavailable")
    return [known[a] for a in sorted(accounts)]


async def restoration_source(conn, cipher, tenant, p, *, department=None, resource_ids=None):
    effect, original = await successful_effect(conn, cipher, tenant, p["source_key"])
    from core.access_lifecycle.provider import restoration_policy

    await restoration_policy(conn, tenant, effect)
    if (
        effect["request_id"] != p["source_request_id"]
        or effect["after_version"] != p["expected_version"]
        or any(original[k] != p[k] for k in ("person_id", "resource_id", "source_account_id"))
        or effect["operation"].endswith("restore_asset")
    ):
        raise GrantError(409, "asset_restore_source_mismatch")
    bindings = effect["object_bindings"]
    if bindings is None:
        bindings = await legacy_bindings(conn, tenant, effect, original)
    accounts, users = references(effect["changes"], before_only=True)
    required, affected = references(effect["changes"])
    required.add(p["source_account_id"])
    if "receiver_account_id" in original:
        required.add(original["receiver_account_id"])
    if not required <= {b["external_id"] for b in bindings} or not affected <= {
        b["identity_user_id"] for b in bindings
    }:
        raise GrantError(409, "asset_restore_source_mismatch")
    current_versions = []
    for binding in bindings:
        receives = binding["external_id"] in accounts or binding["identity_user_id"] in users
        row = await qualified_account(
            conn,
            tenant,
            effect["system"],
            binding["external_id"],
            binding["department_id"],
            receiver=receives,
            allow_inactive=effect["operation"] == "identity.soft_disable",
        )
        if identity_binding(binding["external_id"], row) != binding:
            raise GrantError(403, "asset_restore_account_binding_changed")
        current_versions.append(
            {"external_id": binding["external_id"], "digest": digest(dict(row))}
        )
        if (
            binding["external_id"] == p["source_account_id"]
            and binding["person_id"] != p["person_id"]
        ):
            raise GrantError(403, "asset_restore_account_binding_changed")
        if effect["system"] == "identity":
            protected = await (
                await conn.execute(
                    "SELECT 1 FROM mockcorp_accounts WHERE tenant=%s AND identity_user_id=%s "
                    "AND (data->>'protected'='true' OR data->>'kind'!='personnel') LIMIT 1",
                    (tenant, binding["identity_user_id"]),
                )
            ).fetchone()
            if protected:
                raise GrantError(403, "asset_account_protected_or_unqualified")
    # Old receipts prove what happened; they never grant the current right to
    # write. Resolve every affected parent resource and require it to still be
    # inside the authorized department (and, where known, the current scope).
    if department is None:
        departments = sorted({b["department_id"] for b in bindings})
        if len(departments) != 1:
            raise GrantError(409, "asset_restore_source_mismatch")
        department = departments[0]
    effect["resource_scope"] = await current_parent_bindings(
        conn,
        tenant,
        effect["system"],
        effect["changes"],
        department,
        resource_ids,
        person_id=effect["person_id"],
    )
    if not effect["parent_bindings"]:
        raise GrantError(409, "asset_restore_parent_identity_unproven")
    if effect["parent_bindings"] != parent_instances(effect["resource_scope"]):
        raise GrantError(409, "asset_restore_parent_instance_changed")
    effect["current_binding_versions"] = current_versions
    return effect


def restoration_digest(effect, *, with_resource_scope=True):
    keys = [
        "receipt_key",
        "operation",
        "request_id",
        "resource_id",
        "person_id",
        "system",
        "after_version",
        "object_bindings",
        "current_binding_versions",
    ]
    if with_resource_scope:
        keys.append("resource_scope")
    return digest({k: effect[k] for k in keys})


def restoration_digests(effect):
    """Only summaries that freeze parent revisions can authorize a new write."""
    prior_scope = []
    for item in effect["resource_scope"]:
        prior = {k: v for k, v in item.items() if k not in {"generation", "digest"}}
        prior["digest"] = digest(prior)
        prior_scope.append(prior)
    return {
        restoration_digest(effect),
        restoration_digest({**effect, "resource_scope": prior_scope}),
    }


async def frozen_restoration(conn, cipher, tenant, payload, binding, *, replay=False):
    row = await _scalar(
        conn,
        "SELECT scope FROM asset_inventory_snapshots WHERE tenant=%s AND id=%s",
        (tenant, payload["snapshot_id"]),
    )
    if not row:
        raise GrantError(409, "asset_snapshot_scope_invalid")
    scope = row["scope"]
    system = binding["system"]
    effect = await restoration_source(
        conn,
        cipher,
        tenant,
        payload,
        department=scope["department_id"],
        resource_ids=scope["systems"][system]["resource_ids"],
    )
    # Compatibility must not turn a current query into a frozen past fact.
    # These older summaries contain no parent revision at all. A new plan is
    # required even when the source receipt has sufficient instance evidence.
    unfrozen = {
        restoration_digest(effect, with_resource_scope=False),
        digest({k: effect[k] for k in ("after_version", "resource_id", "person_id", "system")}),
    }
    if not replay and binding["state_digest"] in unfrozen:
        raise GrantError(409, "asset_restore_frozen_parent_version_unproven")
    if effect["system"] != system or (
        not replay and binding["state_digest"] not in restoration_digests(effect)
    ):
        raise GrantError(403, "provider_asset_restore_binding_mismatch")
    return effect
