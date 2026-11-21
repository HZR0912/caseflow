"""Authorized management of mapping/protection facts, separate from tool effects."""

from psycopg.types.json import Jsonb

from core.assets.accounts import qualified_account
from core.assets.contracts import (
    AccountWrite,
    CoverageWrite,
    LicenseFacts,
    MappingWrite,
    MetadataWrite,
    RepoFacts,
)
from core.memory.organization import ensure_active_member, managed_departments_for
from core.policy.opa_client import PolicyContext, PolicyQuery, PolicyResource
from core.tools.grant import GrantError


async def require_manage(conn, policy, subject, department):
    if not await ensure_active_member(conn, subject):
        raise GrantError(403, "asset_management_scope_forbidden")
    depts = await managed_departments_for(conn, subject)
    if department not in depts:
        raise GrantError(403, "asset_management_scope_forbidden")
    result = await policy.authorize(
        PolicyQuery(
            subject=subject,
            action="assets.manage",
            resource=PolicyResource(type="asset_registry", department_id=department),
            context=PolicyContext(
                requester_id=subject.id,
                target_id=subject.id,
                target_department=department,
                managed_departments=depts,
            ),
        )
    )
    if result.degraded:
        raise GrantError(503, "inventory_policy_unavailable")
    if not result.allow:
        raise GrantError(403, "asset_management_forbidden")


async def lock(conn, tenant):
    # Serialize registry edits, including optimistic insert races. Audit appends
    # use their existing independent chain lock inside the same transaction.
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 24))", (tenant,))


def check_version(row, expected):
    if (row["version"] if row else 0) != expected:
        raise GrantError(409, "asset_version_conflict")


class AssetRegistry:
    def __init__(self, approvals):
        self.approvals = approvals

    async def put(self, subject, body: AccountWrite | MappingWrite | MetadataWrite | CoverageWrite):
        async with self.approvals.connection() as conn, conn.transaction():
            await lock(conn, subject.tenant)
            if isinstance(body, MetadataWrite) and isinstance(body.facts, RepoFacts):
                await conn.execute(
                    "SELECT tenant FROM mockcorp_state WHERE tenant=%s FOR UPDATE",
                    (subject.tenant,),
                )
                fenced = await (
                    await conn.execute(
                        "SELECT 1 FROM access_lifecycle_fences f JOIN mockcorp_accounts a "
                        "ON a.tenant=f.tenant AND a.identity_user_id=ANY(f.user_ids) "
                        "WHERE f.tenant=%s AND f.active AND a.system='code' "
                        "AND a.external_id=ANY(%s) LIMIT 1",
                        (subject.tenant, body.facts.owner_account_ids),
                    )
                ).fetchone()
                if fenced:
                    raise GrantError(409, "lifecycle_registration_fenced")
            if isinstance(body, (AccountWrite, MappingWrite)):
                # Registration is also a controllable authorization entrance.
                await conn.execute(
                    "SELECT tenant FROM mockcorp_state WHERE tenant=%s FOR UPDATE",
                    (subject.tenant,),
                )
                bound_fence = await (
                    await conn.execute(
                        "SELECT 1 FROM access_lifecycle_fences f JOIN asset_account_links l "
                        "ON l.tenant=f.tenant AND l.person_id=f.subject_id WHERE f.tenant=%s "
                        "AND f.active AND l.status!='retired' AND l.system=%s AND l.external_id=%s",
                        (subject.tenant, body.system, body.external_id),
                    )
                ).fetchone()
                if bound_fence:
                    raise GrantError(409, "lifecycle_registration_fenced")
                if isinstance(body, MappingWrite):
                    fenced = await (
                        await conn.execute(
                            "SELECT 1 FROM access_lifecycle_fences WHERE tenant=%s AND active "
                            "AND subject_id=%s",
                            (subject.tenant, body.person_id),
                        )
                    ).fetchone()
                else:
                    fenced = await (
                        await conn.execute(
                            "SELECT 1 FROM access_lifecycle_fences WHERE tenant=%s AND active "
                            "AND %s=ANY(user_ids)",
                            (subject.tenant, body.identity_user_id),
                        )
                    ).fetchone()
                if fenced:
                    raise GrantError(409, "lifecycle_registration_fenced")
            if isinstance(body, CoverageWrite):
                target = await (
                    await conn.execute(
                        "SELECT department_id FROM org_members WHERE tenant=%s AND id=%s",
                        (subject.tenant, body.person_id),
                    )
                ).fetchone()
                if not target:
                    raise GrantError(403, "asset_mapping_target_forbidden")
                await require_manage(conn, self.approvals.policy, subject, target["department_id"])
                prior = await (
                    await conn.execute(
                        "SELECT version FROM asset_mapping_coverage "
                        "WHERE tenant=%s AND person_id=%s AND system=%s",
                        (subject.tenant, body.person_id, body.system),
                    )
                ).fetchone()
                check_version(prior, body.expected_version)
                existing = await (
                    await conn.execute(
                        "SELECT 1 FROM asset_account_links WHERE tenant=%s AND person_id=%s "
                        "AND system=%s AND status!='retired' LIMIT 1",
                        (subject.tenant, body.person_id, body.system),
                    )
                ).fetchone()
                if existing and body.status == "confirmed_none":
                    raise GrantError(409, "asset_absence_conflicts_with_mapping")
                await conn.execute(
                    "INSERT INTO asset_mapping_coverage(tenant,person_id,system,status,version) "
                    "VALUES(%s,%s,%s,%s,%s) ON CONFLICT(tenant,person_id,system) "
                    "DO UPDATE SET status=EXCLUDED.status,version=EXCLUDED.version,"
                    "updated_at=now()",
                    (
                        subject.tenant,
                        body.person_id,
                        body.system,
                        body.status,
                        body.expected_version + 1,
                    ),
                )
                kind, rid = "coverage", body.person_id
            elif isinstance(body, MappingWrite):
                row = await (
                    await conn.execute(
                        "SELECT * FROM mockcorp_accounts WHERE tenant=%s AND system=%s "
                        "AND external_id=%s",
                        (subject.tenant, body.system, body.external_id),
                    )
                ).fetchone()
                if not row:
                    raise GrantError(403, "asset_account_unknown_or_forbidden")
                await require_manage(conn, self.approvals.policy, subject, row["department_id"])
                target = await (
                    await conn.execute(
                        "SELECT department_id FROM org_members WHERE tenant=%s AND id=%s",
                        (subject.tenant, body.person_id),
                    )
                ).fetchone()
                if not target or target["department_id"] != row["department_id"]:
                    raise GrantError(403, "asset_mapping_target_forbidden")
                prior = await (
                    await conn.execute(
                        "SELECT version FROM asset_account_links WHERE tenant=%s AND system=%s "
                        "AND external_id=%s AND person_id=%s",
                        (subject.tenant, body.system, body.external_id, body.person_id),
                    )
                ).fetchone()
                check_version(prior, body.expected_version)
                await conn.execute(
                    "INSERT INTO asset_account_links"
                    "(tenant,system,external_id,person_id,status,version) "
                    "VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(tenant,system,external_id,person_id) "
                    "DO UPDATE SET status=EXCLUDED.status,version=EXCLUDED.version,"
                    "updated_at=now()",
                    (
                        subject.tenant,
                        body.system,
                        body.external_id,
                        body.person_id,
                        body.status,
                        body.expected_version + 1,
                    ),
                )
                kind, rid = "mapping", body.external_id
            else:
                await require_manage(conn, self.approvals.policy, subject, body.department_id)
                if isinstance(body, AccountWrite):
                    key = body.external_id
                    prior = await (
                        await conn.execute(
                            "SELECT * FROM mockcorp_accounts WHERE tenant=%s AND system=%s "
                            "AND external_id=%s",
                            (subject.tenant, body.system, key),
                        )
                    ).fetchone()
                    check_version(prior, body.expected_version)
                    if prior and prior["department_id"] != body.department_id:
                        raise GrantError(409, "asset_department_change_requires_reconciliation")
                    if (
                        prior
                        and prior["identity_user_id"] is not None
                        and prior["identity_user_id"] != body.identity_user_id
                    ):
                        raise GrantError(409, "asset_identity_rebinding_requires_reconciliation")
                    previous_sessions = (
                        {s["id"]: s for s in prior["data"]["sessions"]} if prior else {}
                    )
                    sessions = {s.id: s.model_dump(mode="json") for s in body.sessions}
                    if any(
                        sessions.get(sid) != value for sid, value in previous_sessions.items()
                    ) or any(
                        s["status"] == "revoked"
                        for sid, s in sessions.items()
                        if sid not in previous_sessions
                    ):
                        raise GrantError(409, "asset_session_change_requires_provider_effect")
                    if body.identity_user_id:
                        exists = await (
                            await conn.execute(
                                "SELECT state->'users'->%s AS identity FROM mockcorp_state "
                                "WHERE tenant=%s "
                                "AND state->'users' ? %s",
                                (body.identity_user_id, subject.tenant, body.identity_user_id),
                            )
                        ).fetchone()
                        if not exists:
                            raise GrantError(409, "asset_identity_resource_missing")
                        if not exists["identity"]["active"] and any(
                            s["status"] == "active" and sid not in previous_sessions
                            for sid, s in sessions.items()
                        ):
                            raise GrantError(409, "asset_session_change_requires_provider_effect")
                        foreign = await (
                            await conn.execute(
                                "SELECT 1 FROM mockcorp_accounts WHERE tenant=%s "
                                "AND identity_user_id=%s AND department_id!=%s LIMIT 1",
                                (subject.tenant, body.identity_user_id, body.department_id),
                            )
                        ).fetchone()
                        if foreign:
                            raise GrantError(403, "asset_source_identity_outside_scope")
                        # A source Identity ID cannot silently represent two
                        # external accounts in the same system/department.
                        duplicate = await (
                            await conn.execute(
                                "SELECT external_id FROM mockcorp_accounts "
                                "WHERE tenant=%s AND system=%s "
                                "AND identity_user_id=%s AND external_id!=%s",
                                (subject.tenant, body.system, body.identity_user_id, key),
                            )
                        ).fetchone()
                        if duplicate:
                            raise GrantError(409, "asset_source_identity_conflict")
                    await conn.execute(
                        "INSERT INTO mockcorp_accounts(tenant,system,external_id,department_id,"
                        "identity_user_id,data,version) VALUES(%s,%s,%s,%s,%s,%s,%s) "
                        "ON CONFLICT(tenant,system,external_id) DO UPDATE SET data=EXCLUDED.data,"
                        "identity_user_id=EXCLUDED.identity_user_id,"
                        "version=EXCLUDED.version,updated_at=now()",
                        (
                            subject.tenant,
                            body.system,
                            key,
                            body.department_id,
                            body.identity_user_id,
                            Jsonb(body.model_dump(mode="json", exclude={"expected_version"})),
                            body.expected_version + 1,
                        ),
                    )
                    kind, rid = "account", key
                else:
                    key = body.resource_id
                    prior = await (
                        await conn.execute(
                            "SELECT * FROM mockcorp_asset_metadata WHERE tenant=%s AND system=%s "
                            "AND resource_id=%s",
                            (subject.tenant, body.system, key),
                        )
                    ).fetchone()
                    check_version(prior, body.expected_version)
                    if prior and prior["department_id"] != body.department_id:
                        raise GrantError(409, "asset_department_change_requires_reconciliation")
                    if isinstance(body.facts, RepoFacts):
                        if prior and any(
                            prior["data"].get(k) != body.facts.model_dump(mode="json")[k]
                            for k in ("owner_account_ids", "ownership_complete")
                        ):
                            raise GrantError(409, "asset_owner_change_requires_approved_operation")
                        exists = await (
                            await conn.execute(
                                "SELECT 1 FROM org_systems WHERE tenant=%s AND department_id=%s "
                                "AND kind='repo_id' AND resource_id=%s",
                                (subject.tenant, body.department_id, key),
                            )
                        ).fetchone()
                        state = await (
                            await conn.execute(
                                "SELECT state FROM mockcorp_state WHERE tenant=%s FOR UPDATE",
                                (subject.tenant,),
                            )
                        ).fetchone()
                        if not state:
                            raise GrantError(403, "asset_resource_unknown_or_forbidden")
                        for owner in body.facts.owner_account_ids:
                            qualified = await qualified_account(
                                conn,
                                subject.tenant,
                                "code",
                                owner,
                                body.department_id,
                                receiver=True,
                            )
                            if not any(
                                m["repo_id"] == key
                                and m["user_id"] == qualified["identity_user_id"]
                                for m in state["state"]["members"].values()
                            ):
                                raise GrantError(409, "asset_receiver_membership_required")
                        resource_type, collection = "repository", "repos"
                    else:
                        assert isinstance(body.facts, LicenseFacts)
                        if (
                            body.facts.subscription_status in {"cancelled", "expired"}
                            or body.facts.renewal == "disabled"
                        ) and (not prior or prior["data"] != body.facts.model_dump(mode="json")):
                            raise GrantError(
                                409, "asset_subscription_change_requires_provider_evidence"
                            )
                        exists = body.facts.cost_department_id == body.department_id
                        resource_type, collection = "license", "orders"
                    resource = await (
                        await conn.execute(
                            "SELECT 1 FROM mockcorp_state WHERE tenant=%s AND state->%s ? %s",
                            (subject.tenant, collection, key),
                        )
                    ).fetchone()
                    if not exists or not resource:
                        raise GrantError(403, "asset_resource_unknown_or_forbidden")
                    await conn.execute(
                        "INSERT INTO mockcorp_asset_metadata"
                        "(tenant,system,resource_type,resource_id,"
                        "department_id,data,version) VALUES(%s,%s,%s,%s,%s,%s,%s) "
                        "ON CONFLICT(tenant,system,resource_type,resource_id) DO UPDATE "
                        "SET data=EXCLUDED.data,version=EXCLUDED.version,updated_at=now()",
                        (
                            subject.tenant,
                            body.system,
                            resource_type,
                            key,
                            body.department_id,
                            Jsonb(body.facts.model_dump(mode="json")),
                            body.expected_version + 1,
                        ),
                    )
                    kind, rid = "metadata", key
            await self.approvals.audit.append(
                conn,
                subject.tenant,
                subject.id,
                "assets." + kind,
                {
                    "system": body.system,
                    "resource_id": rid,
                    "version": body.expected_version + 1,
                    "source": "authorized_registry",
                    "mode": "initial_registration"
                    if body.expected_version == 0
                    else "observation_or_safety_update",
                },
            )
        return {"version": body.expected_version + 1}
