"""Scoped persistent supplier inventory. No write tool or tenant-state download."""

import asyncio
from datetime import UTC, datetime

import httpx
from core.assets.auth import HEADER, InventorySigner
from core.assets.contracts import AssetResource, InventoryPage, InventoryPageRequest
from core.assets.scope import checked_scope
from core.tools.grant import GrantError
from core.tools.preview_auth import digest
from core.tools.provider_auth import _CurrentPolicy, _ReadConnection
from fastapi import APIRouter, Depends, HTTPException, Request

from apps.api.auth import SubjectDep
from apps.api.settings import Settings, get_settings
from apps.mockcorp.store import PostgresStore

router = APIRouter()
RESOURCE_BUDGET = 1000


def project(conn, scope, system, observed):
    """Each query projects only allowed resources in SQL, before Python/pagination."""
    own = scope.systems[system]
    items, unknowns = [], []
    tenant, dept = scope.tenant, scope.department_id
    if own.mapping_status == "confirmed_none":
        return [], []
    if own.mapping_status != "confirmed":
        # Preserve registered account/protection facts during a mapping conflict;
        # do not select source business resources for an ambiguous identity.
        return [
            AssetResource(
                id="account:" + a["external_id"],
                system=system,
                resource_type="account",
                version=digest([a["version"], a["link_version"], a["claims"]]),
                observed_at=observed,
                protected=a["data"]["protected"],
                protection_reasons=a["data"]["protection_reasons"],
                unknown_reasons=[own.mapping_status],
                facts={
                    "external_id": a["external_id"],
                    "kind": a["data"]["kind"],
                    "mapping_status": own.mapping_status,
                },
            )
            for a in own.accounts
        ], [own.mapping_status]
    users = [a["identity_user_id"] for a in own.accounts if a["identity_user_id"]]
    resources = own.resource_ids
    metadata = {}
    if resources:
        from core.access_lifecycle.scopes import PROVEN_SCOPE

        rows = conn.execute(
            "SELECT m.resource_id,m.data,m.version FROM mockcorp_asset_metadata m "
            "WHERE m.tenant=%s AND m.system=%s AND m.resource_id=ANY(%s) "
            "AND (m.department_id=%s OR EXISTS (SELECT 1 FROM personnel_resource_scopes s "
            "JOIN approval_requests a ON a.tenant=s.tenant AND a.id=s.source_request_id "
            "JOIN mockcorp_resource_versions v ON v.tenant=s.tenant AND "
            "v.resource_id=s.resource_id AND v.collection=CASE s.system WHEN 'code' "
            "THEN 'repos' WHEN 'ticket' THEN 'projects' ELSE 'orders' END "
            "WHERE s.tenant=m.tenant AND s.person_id=%s AND s.system=m.system "
            "AND s.resource_id=m.resource_id AND s.department_id=m.department_id "
            "AND s.generation=v.generation AND NOT v.deleted AND " + PROVEN_SCOPE + "))",
            (tenant, system, resources, dept, scope.person_id),
        ).fetchall()
        metadata = {r[0]: {"facts": r[1], "version": r[2]} for r in rows}

    def add(kind, rid, facts, revision, *, unknown=(), protected=False, reasons=()):
        items.append(
            AssetResource(
                id=kind + ":" + rid,
                system=system,
                resource_type=kind,
                version=digest([revision, facts]),
                observed_at=observed,
                protected=protected,
                protection_reasons=list(reasons),
                unknown_reasons=list(unknown),
                facts={"external_id": rid, **facts},
            )
        )

    def read(collection, clause, params):
        rows = conn.execute(
            "SELECT e.key,e.value,COALESCE(v.version,0) FROM mockcorp_state m "
            "CROSS JOIN LATERAL jsonb_each(m.state->%s) e "
            "LEFT JOIN mockcorp_resource_versions v ON v.tenant=m.tenant "
            "AND v.collection=%s AND v.resource_id=e.key "
            "WHERE m.tenant=%s AND (" + clause + ") ORDER BY e.key LIMIT %s",
            (collection, collection, tenant, *params, RESOURCE_BUDGET + 1),
        ).fetchall()
        if len(rows) > RESOURCE_BUDGET:
            raise GrantError(409, "inventory_resource_budget_exceeded")
        return rows

    actual_users = {r[0]: (r[1], r[2]) for r in read("users", "e.key=ANY(%s)", [users])}
    for account in own.accounts:
        data = account["data"]
        source = actual_users.get(account["identity_user_id"])
        unknown = []
        if source is None:
            unknown.append("source_identity_unknown")
        if data["kind"] == "unknown":
            unknown.append("account_kind_unknown")
        if data["receive_eligible"] is None:
            unknown.append("receiver_eligibility_unknown")
        if system == "identity" and not data["sessions_complete"]:
            unknown.append("session_inventory_unknown")
        if system == "identity" and any(s["status"] == "unknown" for s in data["sessions"]):
            unknown.append("session_status_unknown")
        facts = {
            "identity_user_id": account["identity_user_id"],
            "kind": data["kind"],
            "active": source[0]["active"] if source else None,
            "receive_eligible": data["receive_eligible"],
            "person_id": scope.person_id,
        }
        if system == "identity":
            facts.update(
                sessions=data["sessions"],
                sessions_complete=data["sessions_complete"],
                session_validation="requires_active_identity_and_session_status",
            )
        add(
            "account",
            account["external_id"],
            facts,
            [account["version"], account["link_version"], source[1] if source else 0],
            unknown=unknown,
            protected=data["protected"],
            reasons=data["protection_reasons"]
            or (["protected_account"] if data["protected"] else []),
        )

    if system == "identity":
        for rid, value, rev in read("mailboxes", "e.value->>'user_id'=ANY(%s)", [users]):
            add("mailbox", rid, value, rev)
    elif system == "code":
        outside = conn.execute(
            "SELECT EXISTS(SELECT 1 FROM mockcorp_state m, "
            "LATERAL jsonb_each(m.state->'members') e WHERE m.tenant=%s "
            "AND e.value->>'user_id'=ANY(%s) AND NOT e.value->>'repo_id'=ANY(%s))",
            (tenant, users, resources),
        ).fetchone()[0]
        if outside:
            unknowns.append("assets_outside_resource_scope")
        memberships = read(
            "members",
            "e.value->>'user_id'=ANY(%s) AND e.value->>'repo_id'=ANY(%s)",
            [users, resources],
        )
        relevant = {r[1]["repo_id"] for r in memberships}
        external = {a["external_id"] for a in own.accounts}
        relevant.update(
            rid
            for rid, m in metadata.items()
            if external.intersection(m["facts"].get("owner_account_ids", []))
        )
        for rid, value, rev in read("repos", "e.key=ANY(%s)", [sorted(relevant)]):
            info = metadata.get(rid)
            ownership = (
                info["facts"]
                if info
                else {"owner_account_ids": [], "ownership_complete": False, "responsibilities": {}}
            )
            add(
                "repository",
                rid,
                {**value, **ownership, "owner_is_permission": False},
                [rev, info["version"] if info else 0],
                unknown=[] if ownership["ownership_complete"] else ["ownership_unknown"],
            )
        for rid, value, rev in memberships:
            add("membership", rid, value, rev)
    elif system == "ticket":
        outside = conn.execute(
            "SELECT EXISTS(SELECT 1 FROM mockcorp_state m, "
            "LATERAL jsonb_each(m.state->'tickets') e WHERE m.tenant=%s "
            "AND e.value->>'assignee_id'=ANY(%s) AND NOT e.value->>'project_id'=ANY(%s))",
            (tenant, users, resources),
        ).fetchone()[0]
        if outside:
            unknowns.append("assets_outside_resource_scope")
        tickets = read(
            "tickets",
            "e.value->>'assignee_id'=ANY(%s) AND e.value->>'project_id'=ANY(%s)",
            [users, resources],
        )
        relevant = sorted({t[1]["project_id"] for t in tickets})
        for rid, value, rev in read("projects", "e.key=ANY(%s)", [relevant]):
            add("project", rid, value, rev)
        for rid, value, rev in tickets:
            known = value.get("status") in {"open", "closed"}
            add(
                "ticket",
                rid,
                {**value, "unfinished": value.get("status") == "open" if known else None},
                rev,
                unknown=[] if known else ["ticket_status_unknown"],
            )
    else:
        outside = conn.execute(
            "SELECT EXISTS(SELECT 1 FROM mockcorp_state m, "
            "LATERAL jsonb_each(m.state->'seats') e WHERE m.tenant=%s "
            "AND e.value->>'user_id'=ANY(%s) AND NOT e.value->>'order_id'=ANY(%s))",
            (tenant, users, resources),
        ).fetchone()[0]
        if outside:
            unknowns.append("license_department_unknown_or_outside_scope")
        seats = read(
            "seats",
            "e.value->>'user_id'=ANY(%s) AND e.value->>'order_id'=ANY(%s)",
            [users, resources],
        )
        relevant = sorted({s[1]["order_id"] for s in seats}.intersection(resources))
        for rid, value, rev in seats:
            add(
                "user_binding",
                rid,
                value,
                rev,
                unknown=[] if value["order_id"] in resources else ["license_department_unknown"],
            )
        for rid, value, rev in read("orders", "e.key=ANY(%s)", [relevant]):
            info = metadata.get(rid)
            facts = info["facts"] if info else {}
            # Unbinding, returning capacity and cancelling subscription are
            # distinct facts. None implies refund or avoided future charges.
            license_facts = {
                "item": value["item"],
                "subscription_status": facts.get("subscription_status", "unknown"),
                "renewal": facts.get("renewal", "unknown"),
                "subscription_id": facts.get("subscription_id"),
                "binding_is_refund": False,
                "pool_return_is_cancellation": False,
            }
            unknown = []
            if scope.financial_feedback:
                occupied, pool_revision = conn.execute(
                    "SELECT count(*) FILTER(WHERE s.value->>'active'='true'), "
                    "COALESCE(jsonb_agg(jsonb_build_array(s.key,v.version) ORDER BY s.key),'[]') "
                    "FROM mockcorp_state m CROSS JOIN LATERAL jsonb_each(m.state->'seats') s "
                    "LEFT JOIN mockcorp_resource_versions v ON v.tenant=m.tenant "
                    "AND v.collection='seats' AND v.resource_id=s.key "
                    "WHERE m.tenant=%s AND s.value->>'order_id'=%s",
                    (tenant, rid),
                ).fetchone()
                license_facts.update(
                    facts,
                    quantity=value["quantity"],
                    occupied=occupied,
                    available_pool=max(0, value["quantity"] - occupied),
                    purchased_cents=value["total_cents"],
                    refunded_cents=value["refunded_cents"],
                )
                if not facts.get("costs_complete"):
                    unknown.append("future_costs_unknown")
            else:
                unknown.append("financial_details_restricted")
                pool_revision = None
            if license_facts["subscription_status"] == "unknown":
                unknown.append("subscription_unknown")
            add(
                "license",
                rid,
                license_facts,
                [rev, info["version"] if info else 0, pool_revision],
                unknown=unknown,
            )
    for item in items:
        unknowns.extend(item.unknown_reasons)
    return sorted(items, key=lambda i: i.id), sorted(set(unknowns))


def read_page(store, settings, signer, token, subject, request):
    grant = signer.verify(token, subject, request)
    if not isinstance(store, PostgresStore):
        raise GrantError(503, "inventory_persistent_directory_required")
    with store._connect() as conn, httpx.Client(trust_env=False) as client:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        conn.execute("SET LOCAL statement_timeout='2500ms'")
        if grant.delegation_id:
            from core.access_lifecycle.personnel import read_delegation
            from core.errors import ApprovalError
            from core.tools.stage_provider import approvals_for

            try:
                subject, row = asyncio.run(
                    read_delegation(
                        _ReadConnection(conn),
                        approvals_for(settings, _CurrentPolicy(settings, client)),
                        grant.delegation_id,
                        grant.authority_id,
                        subject.tenant,
                    )
                )
            except ApprovalError as exc:
                raise GrantError(exc.status, exc.detail) from exc
            if row["person_id"] != request.person_id:
                raise GrantError(403, "personnel_inventory_target_mismatch")
        scope = asyncio.run(
            checked_scope(
                _ReadConnection(conn), _CurrentPolicy(settings, client), subject, request.person_id
            )
        )
        if scope != grant.scope:
            raise GrantError(403, "inventory_scope_changed")
        if not grant.delegation_id:
            signer.verify(token, subject, request)
        observed = datetime.now(UTC)
        items, unknowns = project(conn, scope, request.system, observed)
        version = digest([i.model_dump(mode="json", exclude={"observed_at"}) for i in items])
        offset = (
            signer.offset(request.cursor, grant, request.system, version) if request.cursor else 0
        )
        if offset > len(items):
            raise GrantError(409, "inventory_cursor_or_version_changed")
        end = offset + request.page_size
        finished = end >= len(items)
        return InventoryPage(
            system=request.system,
            person_id=request.person_id,
            scope_digest=digest(scope.model_dump(mode="json")),
            observed_at=observed,
            version=version,
            offset=offset,
            total=len(items),
            items=items[offset:end],
            next_cursor=None if finished else signer.cursor(grant, request.system, version, end),
            complete=finished,
            mapping_status=scope.systems[request.system].mapping_status,
            unknown_reasons=unknowns,
        )


@router.post("/v1/inventory/page", response_model=InventoryPage, tags=["inventory"])
def inventory_page(
    body: InventoryPageRequest,
    subject: SubjectDep,
    request: Request,
    settings: Settings = Depends(get_settings),
):
    try:
        return read_page(
            request.app.state.mockcorp.store,
            settings,
            InventorySigner(settings.provider_grant_secret.get_secret_value()),
            request.headers.get(HEADER, ""),
            subject,
            body,
        )
    except GrantError as exc:
        raise HTTPException(exc.status, exc.detail) from exc
