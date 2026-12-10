"""Conditional asset effects inside the existing supplier transaction/receipt store."""

import asyncio
import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime

import httpx
from core.access_lifecycle.undo import seat_restore_has_capacity
from core.assets.accounts import qualified_account
from core.assets.contracts import InventoryScope
from core.assets.evidence import (
    capture_bindings,
    current_parent_bindings,
    frozen_restoration,
    parent_instances,
    successful_effect,
)
from core.assets.operations import ASSET_SCHEMAS
from core.assets.scope import checked_scope
from core.errors import ApprovalError
from core.tools.grant import GrantError
from core.tools.payload import PlanCipher
from core.tools.preview_auth import digest
from core.tools.provider_auth import _CurrentPolicy, _ReadConnection
from psycopg.types.json import Jsonb

from apps.mockcorp.domain import BusinessError, Changes, active_user, require
from apps.mockcorp.inventory import project
from apps.mockcorp.service import error_reply
from apps.mockcorp.store import LogEntry, Outcome, Reply, locked_refund_capacity


def account(
    conn, state, tenant, system, external_id, department, *, receiver=False, allow_departed=False
):
    row = asyncio.run(
        qualified_account(
            _ReadConnection(conn),
            tenant,
            system,
            external_id,
            department,
            receiver=receiver,
            allow_departed=allow_departed,
            lock=True,
        )
    )
    if receiver:
        active_user(state, row["identity_user_id"])
        fence = conn.execute(
            "SELECT 1 FROM access_lifecycle_fences WHERE tenant=%s AND subject_id=%s AND active "
            "AND request_id IS DISTINCT FROM current_setting('caseflow.lifecycle_restore',true)",
            (tenant, row["person_id"]),
        ).fetchone()
        if fence:
            raise BusinessError(409, "asset_receiver_lifecycle_isolated")
    return row["identity_user_id"], row["data"]


def snapshot_scope(conn, settings, subject, p, system, request_id):
    row = conn.execute(
        "SELECT scope,result,actor,person_id FROM asset_inventory_snapshots "
        "WHERE id=%s AND tenant=%s",
        (p["snapshot_id"], subject.tenant),
    ).fetchone()
    if not row or row[3] != p["person_id"]:
        raise BusinessError(403, "asset_snapshot_scope_invalid")
    result = row[1]
    if p.get("case_digest"):
        if system != "money" or not result["systems"]["money"]["complete"]:
            raise BusinessError(409, "asset_inventory_incomplete")
    elif not result["complete"] or any(not s["complete"] for s in result["systems"].values()):
        raise BusinessError(409, "asset_inventory_incomplete")
    scope = InventoryScope.model_validate(row[0])
    current = next(
        (
            i
            for i in settings.auth_credentials
            if i.user_id == row[2] and i.tenant == subject.tenant and i.active
        ),
        None,
    )
    if current is None:
        raise BusinessError(403, "asset_inventory_authority_revoked")
    from apps.api.auth import subject_from_credential

    with httpx.Client(trust_env=False) as client:
        fresh = asyncio.run(
            checked_scope(
                _ReadConnection(conn),
                _CurrentPolicy(settings, client),
                subject_from_credential(current),
                p["person_id"],
            )
        )
    expected = causal_scope(conn, settings, scope, p["snapshot_id"], request_id)
    if fresh != expected or not scope.systems[system].allowed:
        raise BusinessError(403, "asset_inventory_scope_changed")
    return expected


def causal_scope(conn, settings, scope, snapshot_id, request_id):
    """Advance only our confirmed disable effects, without changing frozen scope."""
    expected = scope.model_copy(deep=True)
    rows = conn.execute(
        "SELECT receipt_key FROM mockcorp_asset_effects WHERE tenant=%s AND request_id=%s "
        "AND operation='identity.soft_disable' ORDER BY created_at,receipt_key",
        (scope.tenant, request_id),
    ).fetchall()
    cipher = PlanCipher(settings.execution_encryption_key.get_secret_value())
    for (key,) in rows:
        effect, original = asyncio.run(
            successful_effect(_ReadConnection(conn), cipher, scope.tenant, key)
        )
        if original["snapshot_id"] != snapshot_id:
            continue
        for change in effect["changes"]:
            if change["collection"] == "accounts":
                account = next(
                    (
                        a
                        for a in expected.systems["identity"].accounts
                        if a["external_id"] == change["id"]
                    ),
                    None,
                )
                before = change["before"]
                after = {
                    **before,
                    "sessions": [{**s, "status": "revoked"} for s in before["sessions"]],
                }
                if (
                    not account
                    or account["data"] != before
                    or change["after"] != after
                    or account["version"] + 1 != change["after_revision"]
                    or change["id"] != original["source_account_id"]
                ):
                    raise BusinessError(403, "asset_inventory_scope_changed")
                account["data"] = deepcopy(after)
                account["version"] = change["after_revision"]
            else:
                if (
                    change["collection"] not in {"users", "mailboxes"}
                    or not change["before"]
                    or change["after"] != {**change["before"], "active": False}
                    or (
                        change["id"]
                        if change["collection"] == "users"
                        else change["before"]["user_id"]
                    )
                    != original["source_account_id"]
                ):
                    raise BusinessError(403, "asset_inventory_scope_changed")
                current = conn.execute(
                    "SELECT state->%s->%s FROM mockcorp_state WHERE tenant=%s",
                    (change["collection"], change["id"], scope.tenant),
                ).fetchone()
                if (
                    not current
                    or current[0] != change["after"]
                    or revision(conn, scope.tenant, change) != change["after_revision"]
                ):
                    raise BusinessError(403, "asset_inventory_scope_changed")
    return expected


def revision(conn, tenant, change):
    if change["collection"] == "metadata":
        row = conn.execute(
            "SELECT version FROM mockcorp_asset_metadata WHERE tenant=%s AND system=%s "
            "AND resource_id=%s",
            (tenant, change["system"], change["id"]),
        ).fetchone()
    elif change["collection"] == "accounts":
        row = conn.execute(
            "SELECT version FROM mockcorp_accounts WHERE tenant=%s AND system=%s "
            "AND external_id=%s",
            (tenant, change["system"], change["id"]),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT version FROM mockcorp_resource_versions WHERE tenant=%s AND collection=%s "
            "AND resource_id=%s",
            (tenant, change["collection"], change["id"]),
        ).fetchone()
    return row[0] if row else 0


def write_extra(conn, tenant, changes):
    for c in changes:
        if c["collection"] == "metadata":
            conn.execute(
                "UPDATE mockcorp_asset_metadata SET data=%s,version=version+1,"
                "updated_at=now() WHERE tenant=%s AND system=%s AND resource_id=%s",
                (Jsonb(c["after"]), tenant, c["system"], c["id"]),
            )
        elif c["collection"] == "accounts":
            conn.execute(
                "UPDATE mockcorp_accounts SET data=%s,version=version+1,updated_at=now() "
                "WHERE tenant=%s AND system=%s AND external_id=%s",
                (Jsonb(c["after"]), tenant, c["system"], c["id"]),
            )


def restore(conn, state, tenant, p, system, scope, request_id, settings, binding):
    source_effect = asyncio.run(
        frozen_restoration(
            _ReadConnection(conn),
            PlanCipher(settings.execution_encryption_key.get_secret_value()),
            tenant,
            p,
            binding,
        )
    )
    if source_effect["system"] != system:
        raise BusinessError(409, "asset_restore_source_mismatch")
    # Compare both actual content and revision: an ABA edit must not disappear.
    changes = source_effect["changes"]
    for c in changes:
        if c["collection"] in {"metadata", "accounts"}:
            table, field = (
                ("mockcorp_asset_metadata", "resource_id")
                if c["collection"] == "metadata"
                else ("mockcorp_accounts", "external_id")
            )
            current = conn.execute(
                f"SELECT data FROM {table} WHERE tenant=%s AND system=%s AND {field}=%s",
                (tenant, c["system"], c["id"]),
            ).fetchone()
            actual = current[0] if current else None
        else:
            actual = state[c["collection"]].get(c["id"])
        if actual != c["after"] or revision(conn, tenant, c) != c["after_revision"]:
            raise BusinessError(409, "asset_restore_external_change")
        if c["collection"] == "members" and c["before"]:
            active_user(state, c["before"]["user_id"])
            if any(
                m["repo_id"] == c["before"]["repo_id"]
                and m["user_id"] == c["before"]["user_id"]
                and m["id"] != c["id"]
                for m in state["members"].values()
            ):
                raise BusinessError(409, "asset_restore_membership_exists")
            occupied = {m["user_id"] for m in state["members"].values()}
            if c["before"]["user_id"] not in occupied and len(occupied) >= state["code_seat_limit"]:
                raise BusinessError(409, "asset_restore_capacity_unavailable")
        if c["collection"] == "tickets" and c["before"].get("assignee_id"):
            active_user(state, c["before"]["assignee_id"])
        if c["collection"] == "seats" and c["before"]["active"]:
            order = require(state, "orders", c["before"]["order_id"])
            active_user(state, c["before"]["user_id"])
            occupied = [s for s in state["seats"].values() if s["active"] and s["id"] != c["id"]]
            if not asyncio.run(
                seat_restore_has_capacity(
                    _ReadConnection(conn),
                    tenant,
                    order,
                    c["id"],
                    already_active=bool(actual and actual["active"]),
                )
            ):
                raise BusinessError(409, "asset_restore_capacity_unavailable")
            if any(
                s["user_id"] == c["before"]["user_id"] and s["item"] == c["before"]["item"]
                for s in occupied
            ):
                raise BusinessError(409, "asset_restore_capacity_unavailable")
        if c["collection"] == "metadata":
            for owner in c["before"].get("owner_account_ids", []):
                owner_user, _ = account(
                    conn, state, tenant, "code", owner, scope.department_id, receiver=True
                )
                if not any(
                    m["repo_id"] == c["id"] and m["user_id"] == owner_user
                    for m in state["members"].values()
                ):
                    raise BusinessError(409, "asset_receiver_membership_required")
    inverse = [{**c, "before": c["after"], "after": c["before"]} for c in changes]
    for c in inverse:
        if c["collection"] not in {"metadata", "accounts"}:
            if c["after"] is None:
                state[c["collection"]].pop(c["id"], None)
            else:
                state[c["collection"]][c["id"]] = c["after"]
        # Restoring identity never resurrects revoked sessions.
        elif c["collection"] == "accounts":
            c["after"] = {**c["after"], "sessions": c["before"]["sessions"]}
    return inverse


def mutate(conn, state, subject, operation, p, scope, request_id, settings, binding):
    tenant, system = subject.tenant, operation.split(".")[0]
    from core.access_lifecycle.provider import allow_departed, check

    check(conn, state, tenant, request_id, operation, scope, p)
    source, data = account(
        conn,
        state,
        tenant,
        system,
        p["source_account_id"],
        scope.department_id,
        allow_departed=allow_departed(conn, tenant, request_id),
    )
    if not any(a["external_id"] == p["source_account_id"] for a in scope.systems[system].accounts):
        raise BusinessError(403, "asset_source_not_in_scope")
    if operation.endswith("restore_asset"):
        return restore(conn, state, tenant, p, system, scope, request_id, settings, binding)
    if operation == "code.grant_member":
        # provider.check has independently revalidated the exact template/parent/absence.
        active_user(state, source)
        if not any(m["user_id"] == source and m["active"] for m in state["mailboxes"].values()):
            raise BusinessError(409, "active_mailbox_required")
        occupied = {m["user_id"] for m in state["members"].values()}
        if source not in occupied and len(occupied) >= state["code_seat_limit"]:
            raise BusinessError(409, "code_seat_limit")
        mid = p["resource_id"].split(":", 1)[1]
        member = {
            "id": mid,
            "repo_id": p["repo_id"],
            "user_id": source,
            "permission": p["permission"],
        }
        state["members"][mid] = member
        return [dict(collection="members", id=mid, before=None, after=member)]
    observed, _ = project(conn, scope, system, datetime.now(UTC))
    resource = next((r for r in observed if r.id == p["resource_id"]), None)
    if not resource or resource.version != p["expected_version"]:
        raise BusinessError(409, "asset_version_conflict")
    if resource.protected or resource.unknown_reasons:
        raise BusinessError(409, "asset_resource_protected_or_unknown")
    kind, rid = p["resource_id"].split(":", 1)
    changes = Changes(state)
    extra = []
    receiver = None
    if "receiver_account_id" in p:
        row = conn.execute(
            "SELECT a.identity_user_id,a.data,a.version,"
            "(SELECT jsonb_agg(jsonb_build_array(l.person_id,l.status,l.version) "
            "ORDER BY l.person_id) FROM asset_account_links l WHERE l.tenant=a.tenant "
            "AND l.system=a.system AND l.external_id=a.external_id AND l.status!='retired') "
            "FROM mockcorp_accounts a WHERE a.tenant=%s AND a.system=%s AND a.external_id=%s "
            "AND a.department_id=%s",
            (tenant, system, p["receiver_account_id"], scope.department_id),
        ).fetchone()
        if (
            not row
            or digest(
                dict(zip(("identity_user_id", "data", "version", "claims"), row, strict=True))
            )
            != p["receiver_version"]
        ):
            raise BusinessError(409, "asset_receiver_version_changed")
        receiver, _ = account(
            conn,
            state,
            tenant,
            system,
            p["receiver_account_id"],
            scope.department_id,
            receiver=True,
        )
        if receiver == source:
            raise BusinessError(409, "asset_receiver_is_source")
    if operation == "code.transfer_owner":
        if kind != "repository":
            raise BusinessError(422, "asset_resource_type_invalid")
        meta = conn.execute(
            "SELECT data FROM mockcorp_asset_metadata WHERE tenant=%s AND "
            "system='code' AND resource_id=%s",
            (tenant, rid),
        ).fetchone()[0]
        if (
            not meta["ownership_complete"]
            or p["source_account_id"] not in meta["owner_account_ids"]
        ):
            raise BusinessError(409, "asset_owner_unknown_or_changed")
        if not any(
            m["repo_id"] == rid and m["user_id"] == receiver for m in state["members"].values()
        ):
            raise BusinessError(409, "asset_receiver_membership_required")
        after = {
            **meta,
            "owner_account_ids": sorted(
                (set(meta["owner_account_ids"]) - {p["source_account_id"]})
                | {p["receiver_account_id"]}
            ),
        }
        extra.append(dict(collection="metadata", system="code", id=rid, before=meta, after=after))
    elif operation in {"code.revoke_member", "code.adjust_permission"}:
        if kind != "membership":
            raise BusinessError(422, "asset_resource_type_invalid")
        member = require(state, "members", rid)
        if member["user_id"] != source:
            raise BusinessError(403, "asset_source_mismatch")
        meta = conn.execute(
            "SELECT data FROM mockcorp_asset_metadata WHERE tenant=%s AND "
            "system='code' AND resource_id=%s",
            (tenant, member["repo_id"]),
        ).fetchone()
        if not meta or not meta[0]["ownership_complete"]:
            raise BusinessError(409, "asset_owner_unknown_or_changed")
        if p["source_account_id"] in meta[0]["owner_account_ids"]:
            raise BusinessError(409, "asset_owner_transfer_required")
        if operation == "code.revoke_member":
            changes.diff.append(
                dict(collection="members", id=rid, before=deepcopy(member), after=None)
            )
            del state["members"][rid]
        else:
            changes.put("members", {**member, "permission": p["permission"]})
    elif operation == "ticket.transfer_assignee":
        if kind != "ticket":
            raise BusinessError(422, "asset_resource_type_invalid")
        ticket = require(state, "tickets", rid)
        if ticket["assignee_id"] != source or ticket["status"] != "open":
            raise BusinessError(409, "asset_ticket_not_transferable")
        changes.put("tickets", {**ticket, "assignee_id": receiver})
    elif operation in {"money.unbind_seat", "money.rebind_seat"}:
        if kind != "user_binding" or not scope.financial_feedback:
            raise BusinessError(403, "asset_financial_authority_required")
        seat = require(state, "seats", rid)
        order = require(state, "orders", seat["order_id"])
        availability, pending, active, claims = locked_refund_capacity(conn, tenant, state, order)
        held = next((q for q in claims if q["seat_id"] == rid), None)
        case_stop = operation == "money.unbind_seat" and p.get("case_digest")
        if (
            seat["user_id"] != source
            or availability.blocked
            or rid in availability.refunded_ids
            or ((receiver or case_stop) and not seat["active"])
        ):
            raise BusinessError(409, "asset_seat_source_changed")
        if case_stop:
            row = conn.execute(
                "SELECT snapshot FROM approval_requests WHERE tenant=%s AND id=%s",
                (tenant, request_id),
            ).fetchone()
            case = (row[0].get("seat_aftercare") if row else None) or {}
            if (
                not held
                or held["state"] != "reserved"
                or held["asset_request_id"] != request_id
                or held["stop_receipt_key"]
                or case.get("kind") != "refund_stop"
                or case.get("case_id") != str(held["case_id"])
                or case.get("claim_id") != held["id"]
                or digest(case) != p["case_digest"]
                or not order.get("quote")
                or order["item"] != seat["item"]
            ):
                raise BusinessError(409, "seat_refund_stop_claim_changed")
            status = conn.execute(
                "SELECT status FROM procurement_seat_refund_cases WHERE tenant=%s AND id=%s",
                (tenant, held["case_id"]),
            ).fetchone()
            if status != ("pending_stop",):
                raise BusinessError(409, "seat_refund_stop_claim_changed")
        elif held:
            raise BusinessError(409, "seat_refund_claim_changed")
        if receiver:
            occupied = [s for s in state["seats"].values() if s["active"] and s["id"] != rid]
            if len(active) + availability.refunded_count + pending > order["quantity"] or any(
                s["user_id"] == receiver and s["item"] == seat["item"] for s in occupied
            ):
                raise BusinessError(409, "asset_seat_capacity_unavailable")
        if p.get("case_digest") and not case_stop:
            from core.procurement.intake import license_usage

            if not receiver or order["item"] != seat["item"]:
                raise BusinessError(409, "asset_seat_source_changed")
            receiver_person = asyncio.run(
                qualified_account(
                    _ReadConnection(conn),
                    tenant,
                    system,
                    p["receiver_account_id"],
                    scope.department_id,
                    receiver=True,
                    lock=True,
                )
            )["person_id"]
            order_ids = [o["id"] for o in state["orders"].values() if o["item"] == seat["item"]]
            try:
                usage = asyncio.run(license_usage(_ReadConnection(conn), tenant, order_ids))
            except ApprovalError as exc:
                raise BusinessError(exc.status, exc.detail) from exc
            if any(receiver_person in entry["reserved_people"] for entry in usage.values()):
                raise BusinessError(409, "asset_seat_receiver_reserved")
            changes.put("seats", {**seat, "user_id": receiver})
        else:
            changes.put(
                "seats", {**seat, "active": receiver is not None, "user_id": receiver or source}
            )
    elif operation == "identity.soft_disable":
        if kind != "account" or rid != p["source_account_id"] or not data["sessions_complete"]:
            raise BusinessError(409, "asset_identity_sessions_unknown")
        protected = conn.execute(
            "SELECT 1 FROM mockcorp_accounts WHERE tenant=%s AND identity_user_id=%s "
            "AND (data->>'protected'='true' OR data->>'kind'!='personnel') LIMIT 1",
            (tenant, source),
        ).fetchone()
        if protected:
            raise BusinessError(403, "asset_account_protected_or_unqualified")
        user = require(state, "users", source)
        changes.put("users", {**user, "active": False})
        for mailbox in list(state["mailboxes"].values()):
            if mailbox["user_id"] == source:
                changes.put("mailboxes", {**mailbox, "active": False})
        extra.append(
            dict(
                collection="accounts",
                system="identity",
                id=rid,
                before=data,
                after={**data, "sessions": [{**s, "status": "revoked"} for s in data["sessions"]]},
            )
        )
    else:
        raise BusinessError(422, "asset_operation_unknown")
    return changes.diff + extra


def execute_asset(store, settings, subject, call, operation, payload, key, *, dry_run=False):
    p = ASSET_SCHEMAS[operation].model_validate(payload).model_dump(mode="json")
    fingerprint = hashlib.sha256(
        json.dumps(
            {"operation": operation, "payload": p},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
    ).hexdigest()

    def handle(state, receipt, conn):
        from core.tools.stage_provider import validate_stage_call

        if p.get("case_digest"):
            # Use the same lock order as revocation: request, then gate. The store
            # already holds the supplier state lock, so refunds/binds cannot race the write.
            conn.execute(
                "SELECT id FROM approval_requests WHERE tenant=%s AND id=%s FOR SHARE",
                (subject.tenant, call.request_id),
            )
            conn.execute(
                "SELECT gate_id FROM approval_gates WHERE tenant=%s AND request_id=%s "
                "AND gate_id=%s FOR SHARE",
                (subject.tenant, call.request_id, call.gate_id),
            )
        validate_stage_call(store, settings, subject, call, operation, p, key)
        if receipt:
            if receipt["fingerprint"] != fingerprint:
                return Outcome(error_reply(409, "idempotency_key_conflict"))
            return Outcome(
                Reply(receipt["status"], receipt["body"], {"Idempotency-Replayed": "true"}),
                log=LogEntry(replayed=True, dry_run=dry_run),
            )
        try:
            from core.access_lifecycle.provider import allow_departed

            scope = snapshot_scope(
                conn, settings, subject, p, operation.split(".")[0], call.request_id
            )
            original = deepcopy(state)
            gate = conn.execute(
                "SELECT contract FROM approval_gates WHERE tenant=%s AND request_id=%s "
                "AND gate_id=%s",
                (subject.tenant, call.request_id, call.gate_id),
            ).fetchone()
            binding = gate[0]["resource_bindings"][call.step_id]
            effects = mutate(
                conn, state, subject, operation, p, scope, call.request_id, settings, binding
            )
            bindings = asyncio.run(
                capture_bindings(
                    _ReadConnection(conn),
                    subject.tenant,
                    operation.split(".")[0],
                    scope.department_id,
                    p,
                    effects,
                    allow_departed=allow_departed(conn, subject.tenant, call.request_id),
                )
            )
            parents = parent_instances(
                asyncio.run(
                    current_parent_bindings(
                        _ReadConnection(conn),
                        subject.tenant,
                        operation.split(".")[0],
                        effects,
                        p["department_id"]
                        if operation == "code.grant_member"
                        else scope.department_id,
                        [p["repo_id"]]
                        if operation == "code.grant_member"
                        else scope.systems[operation.split(".")[0]].resource_ids,
                        person_id=p["person_id"],
                    )
                )
            )
            from apps.mockcorp.asset_invariants import check_owner_changes

            check_owner_changes(conn, subject.tenant, original, state)
            if not dry_run:
                write_extra(conn, subject.tenant, effects)
                conn.execute(
                    "UPDATE mockcorp_state SET state=%s WHERE tenant=%s",
                    (Jsonb(state), subject.tenant),
                )
                for c in effects:
                    c["after_revision"] = revision(conn, subject.tenant, c)
                after_version = digest(effects)
                conn.execute(
                    "INSERT INTO mockcorp_asset_effects(tenant,receipt_key,operation,request_id,"
                    "resource_id,system,person_id,changes,after_version,object_bindings,"
                    "parent_bindings) "
                    "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        subject.tenant,
                        key,
                        operation,
                        call.request_id,
                        p["resource_id"],
                        operation.split(".")[0],
                        p["person_id"],
                        Jsonb(effects),
                        after_version,
                        Jsonb(bindings),
                        Jsonb(parents),
                    ),
                )
                if operation == "money.unbind_seat" and p.get("case_digest"):
                    linked = conn.execute(
                        "UPDATE procurement_seat_refund_claims SET stop_receipt_key=%s "
                        "WHERE tenant=%s AND asset_request_id=%s AND seat_id=%s "
                        "AND state='reserved' AND stop_receipt_key IS NULL RETURNING id",
                        (key, subject.tenant, call.request_id, p["resource_id"].split(":", 1)[1]),
                    ).fetchone()
                    if not linked:
                        raise BusinessError(409, "seat_refund_stop_claim_changed")
                from core.access_lifecycle.expiry import provider_complete

                source = conn.execute(
                    "SELECT snapshot FROM approval_requests WHERE tenant=%s AND id=%s",
                    (subject.tenant, call.request_id),
                ).fetchone()
                provider_complete(conn, subject.tenant, source[0].get("lifecycle", {}))
                if operation in {
                    "code.grant_member",
                    "code.adjust_permission",
                    "code.restore_asset",
                }:
                    from core.access_lifecycle.role_change import record_grant

                    record_grant(conn, subject.tenant, call, p, key, effects, source[0])
            else:
                after_version = None
            rid = p["resource_id"].split(":", 1)[1]
            return Outcome(
                Reply(
                    200,
                    {
                        "operation": operation,
                        "dry_run": dry_run,
                        "result": {"id": rid, "version": after_version},
                        "diff": effects,
                        "object_bindings": bindings,
                        "parent_bindings": parents,
                    },
                ),
                persist=not dry_run,
                fingerprint=fingerprint,
                log=LogEntry(dry_run=dry_run, result_id=rid),
            )
        except (BusinessError, GrantError) as exc:
            code = exc.code if isinstance(exc, BusinessError) else exc.detail
            return Outcome(
                error_reply(exc.status, code), log=LogEntry(dry_run=dry_run, error_code=code)
            )

    return store.transact(
        subject.tenant, key, handle, operation=operation, actor=subject.id, transaction_context=True
    )
