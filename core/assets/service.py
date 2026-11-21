"""Concurrent bounded inventory, durable progress and reauthorized snapshot reads."""

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import httpx
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from core.assets.auth import HEADER, InventorySigner
from core.assets.contracts import (
    SYSTEMS,
    InventoryFailure,
    InventoryPage,
    InventorySnapshot,
    SystemInventory,
)
from core.assets.scope import authorize, checked_scope
from core.memory.organization import ensure_active_member, managed_departments_for
from core.tools.grant import GrantError
from core.tools.preview_auth import digest

MAX_PAGES = 100
MAX_ITEMS = 5000
SYSTEM_TIMEOUT = 20


class InventoryService:
    def __init__(self, approvals, secret, base_url, *, client=None, delegation=None):
        self.approvals = approvals
        self.signer = InventorySigner(secret)
        self.base_url = base_url.rstrip("/")
        self.client = client
        self.delegation = delegation

    async def targets(self, subject):
        async with self.approvals.connection() as conn:
            await ensure_active_member(conn, subject)
            depts = await managed_departments_for(conn, subject)
            specialist = subject.has_role("team_lead", "hr", "finance", "security_admin", "admin")
            rows = await (
                await conn.execute(
                    "SELECT m.id,m.department_id FROM org_members m JOIN org_departments d "
                    "ON m.tenant=d.tenant AND m.department_id=d.id WHERE m.tenant=%s AND d.active "
                    "AND m.department_id=ANY(%s) AND (%s OR m.id=%s) ORDER BY m.id LIMIT 201",
                    (subject.tenant, depts, specialist, subject.id),
                )
            ).fetchall()
            result = []
            for row in rows[:200]:
                _, allowed = await authorize(conn, self.approvals.policy, subject, row["id"])
                if allowed:
                    result.append(row)
            return {"items": result, "complete": len(rows) <= 200}

    async def issue(self, subject, body):
        async with self.approvals.connection() as conn:
            if self.delegation:
                from core.access_lifecycle.personnel import read_delegation

                _, row = await read_delegation(
                    conn, self.approvals, self.delegation, subject.id, subject.tenant
                )
                if row["person_id"] != body.person_id:
                    raise GrantError(403, "personnel_inventory_target_mismatch")
            scope = await checked_scope(conn, self.approvals.policy, subject, body.person_id)
        return scope, self.signer.issue(
            scope,
            body.page_size,
            delegation_id=self.delegation,
            authority_id=subject.id if self.delegation else None,
        )

    async def persist_system(self, snapshot_id, system, result):
        async with self.approvals.connection() as conn, conn.transaction():
            # jsonb_set changes only one system; concurrent completed systems
            # cannot overwrite one another's committed progress.
            await conn.execute(
                "UPDATE asset_inventory_snapshots SET result=jsonb_set(result,%s,%s), "
                "updated_at=now() WHERE id=%s",
                (["systems", system], Jsonb(result.model_dump(mode="json")), snapshot_id),
            )

    async def collect_system(self, client, bearer, token, scope, body, system, snapshot_id):
        result = SystemInventory(system=system)
        own = scope.systems[system]
        if not own.allowed:
            result.status = "forbidden"
            result.unknown_reasons = ["system_read_forbidden"]
        else:
            try:
                async with asyncio.timeout(SYSTEM_TIMEOUT):
                    cursor, seen_cursors, seen_ids, total = None, set(), set(), None
                    for _ in range(MAX_PAGES):
                        response = await client.post(
                            self.base_url + "/v1/inventory/page",
                            json={
                                "system": system,
                                "person_id": body.person_id,
                                "page_size": body.page_size,
                                "cursor": cursor,
                            },
                            headers={"Authorization": bearer, HEADER: token},
                            timeout=5,
                        )
                        if response.status_code != 200:
                            if response.status_code in {401, 403}:
                                raise GrantError(403, "forbidden")
                            if response.status_code == 409:
                                raise GrantError(409, "version_changed")
                            raise GrantError(503, "supplier_unavailable")
                        page = InventoryPage.model_validate(response.json())
                        if (
                            page.system != system
                            or page.person_id != body.person_id
                            or page.scope_digest != digest(scope.model_dump(mode="json"))
                            or page.mapping_status != own.mapping_status
                        ):
                            raise GrantError(409, "page_binding_mismatch")
                        if page.offset != len(result.items):
                            raise GrantError(409, "pagination_gap")
                        if total is not None and (
                            total != page.total or result.version != page.version
                        ):
                            raise GrantError(409, "version_changed")
                        ids = [item.id for item in page.items]
                        if (
                            len(set(ids)) != len(ids)
                            or seen_ids.intersection(ids)
                            or any(i.system != system for i in page.items)
                        ):
                            raise GrantError(409, "pagination_duplicate")
                        if (
                            len(page.items) > body.page_size
                            or len(result.items) + len(page.items) > MAX_ITEMS
                            or len(result.items) + len(page.items) > page.total
                        ):
                            raise GrantError(409, "pagination_budget_exceeded")
                        seen_ids.update(ids)
                        total, result.version = page.total, page.version
                        result.items.extend(page.items)
                        result.pages += 1
                        result.observed_at = page.observed_at
                        result.next_cursor = page.next_cursor
                        result.unknown_reasons = sorted(
                            set(result.unknown_reasons + page.unknown_reasons)
                        )
                        if page.mapping_status not in {"confirmed", "confirmed_none"}:
                            result.unknown_reasons = sorted(
                                set([*result.unknown_reasons, page.mapping_status])
                            )
                        if page.complete:
                            if page.next_cursor or len(result.items) != total:
                                raise GrantError(409, "pagination_incomplete")
                            result.complete = not result.unknown_reasons
                            result.status = "complete" if result.complete else "unknown"
                            break
                        if (
                            not page.items
                            or not page.next_cursor
                            or page.next_cursor in seen_cursors
                            or page.next_cursor == cursor
                        ):
                            raise GrantError(409, "pagination_loop_or_incomplete")
                        seen_cursors.add(page.next_cursor)
                        cursor = page.next_cursor
                        await self.persist_system(snapshot_id, system, result)
                    else:
                        raise GrantError(409, "pagination_budget_exceeded")
            except (TimeoutError, httpx.TimeoutException):
                result.status = "timeout"
                result.unknown_reasons.append("system_timeout")
            except (ValidationError, ValueError):
                result.status = "invalid_response"
                result.unknown_reasons.append("supplier_schema_invalid")
            except httpx.HTTPError:
                result.status = "unavailable"
                result.unknown_reasons.append("supplier_unavailable")
            except GrantError as exc:
                result.status = exc.detail
                result.unknown_reasons.append(exc.detail)
        if result.status not in {"complete", "unknown", "collecting"}:
            result.error = InventoryFailure(
                code=result.status,
                retryable=result.status
                in {"timeout", "unavailable", "supplier_unavailable", "version_changed"},
            )
        await self.persist_system(snapshot_id, system, result)

    async def create(self, subject, body, bearer):
        scope, token = await self.issue(subject, body)
        now, sid = datetime.now(UTC), str(uuid4())
        snapshot = InventorySnapshot(
            id=sid,
            tenant=subject.tenant,
            actor=subject.id,
            person_id=body.person_id,
            status="collecting",
            scope_digest=digest(scope.model_dump(mode="json")),
            systems={s: SystemInventory(system=s) for s in SYSTEMS},
            created_at=now,
            updated_at=now,
        )
        async with self.approvals.connection() as conn, conn.transaction():
            await conn.execute(
                "INSERT INTO asset_inventory_snapshots"
                "(id,tenant,actor,person_id,scope_digest,scope,status,result) "
                "VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    sid,
                    subject.tenant,
                    subject.id,
                    body.person_id,
                    snapshot.scope_digest,
                    Jsonb(scope.model_dump(mode="json")),
                    "collecting",
                    Jsonb(snapshot.model_dump(mode="json")),
                ),
            )
            await self.approvals.audit.append(
                conn,
                subject.tenant,
                subject.id,
                "inventory.started",
                {
                    "snapshot_id": sid,
                    "person_id": body.person_id,
                    "scope_digest": snapshot.scope_digest,
                },
            )
        async with httpx.AsyncClient() if self.client is None else _borrow(self.client) as client:
            await asyncio.gather(
                *(self.collect_system(client, bearer, token, scope, body, s, sid) for s in SYSTEMS)
            )
        async with self.approvals.connection() as conn, conn.transaction():
            row = await (
                await conn.execute(
                    "SELECT result FROM asset_inventory_snapshots WHERE id=%s FOR UPDATE",
                    (sid,),
                )
            ).fetchone()
            snapshot = InventorySnapshot.model_validate(row["result"])
            snapshot.complete = all(s.complete for s in snapshot.systems.values())
            snapshot.status = "complete" if snapshot.complete else "partial"
            snapshot.updated_at = datetime.now(UTC)
            await conn.execute(
                "UPDATE asset_inventory_snapshots SET result=%s,status=%s,updated_at=now() "
                "WHERE id=%s",
                (Jsonb(snapshot.model_dump(mode="json")), snapshot.status, sid),
            )
            await self.approvals.audit.append(
                conn,
                subject.tenant,
                subject.id,
                "inventory.observed",
                {
                    "snapshot_id": sid,
                    "status": snapshot.status,
                    "systems": {s: v.status for s, v in snapshot.systems.items()},
                },
            )
        return await self.get(subject, sid)

    async def get(self, subject, snapshot_id):
        async with self.approvals.connection() as conn:
            await ensure_active_member(conn, subject)
            row = await (
                await conn.execute(
                    "SELECT * FROM asset_inventory_snapshots "
                    "WHERE id=%s AND tenant=%s AND actor=%s",
                    (snapshot_id, subject.tenant, subject.id),
                )
            ).fetchone()
            if not row:
                raise GrantError(404, "inventory_not_found")
            scope = await checked_scope(conn, self.approvals.policy, subject, row["person_id"])
            if digest(scope.model_dump(mode="json")) != row["scope_digest"]:
                raise GrantError(403, "inventory_scope_changed")
            return InventorySnapshot.model_validate(
                {**row["result"], "updated_at": row["updated_at"]}
            )

    async def latest(self, subject, person_id):
        async with self.approvals.connection() as conn:
            await checked_scope(conn, self.approvals.policy, subject, person_id)
            row = await (
                await conn.execute(
                    "SELECT id FROM asset_inventory_snapshots "
                    "WHERE tenant=%s AND actor=%s AND person_id=%s "
                    "ORDER BY created_at DESC,id DESC LIMIT 1",
                    (subject.tenant, subject.id, person_id),
                )
            ).fetchone()
        return await self.get(subject, str(row["id"])) if row else None


class _borrow:
    def __init__(self, client):
        self.client = client

    async def __aenter__(self):
        return self.client

    async def __aexit__(self, *exc):
        pass
