"""P7 procurement API: catalog/quote reads, submission, account and threshold config.

Dependencies are injectable so the isolated integration suite can point them at the
in-process MockCorp and the test settings without monkeypatching module globals.
"""

from __future__ import annotations

import logging
from contextlib import nullcontext
from datetime import datetime
from time import perf_counter
from typing import Annotated
from uuid import UUID

import httpx
from core.errors import ApprovalError
from core.graph.contracts import StrictModel
from core.policy.opa_client import PolicySubject
from core.procurement import intake, refunds, seat_aftercare, seat_refund_reviews, supplier
from core.procurement import policy as threshold_policy
from core.tools.payload import PreparedApproval
from fastapi import APIRouter, Depends, Header, Query, Request
from psycopg.pq import TransactionStatus
from pydantic import Field

from apps.api.approvals import ApprovalDep
from apps.api.assets import InventoryDep
from apps.api.auth import SubjectDep
from apps.api.settings import Settings, get_settings

router = APIRouter(prefix="/v1/procurement", tags=["procurement"])
timings = logging.getLogger("caseflow.procurement.timing")


class ManualCloseRequest(StrictModel):
    reason: str = Field(min_length=1, max_length=1000)


class ThresholdWrite(StrictModel):
    threshold_cents: int = Field(strict=True, ge=0, le=100_000_000)
    reason: str = Field(min_length=1, max_length=500)
    effective_from: datetime | None = None


def get_settings_dep(request: Request):
    """Prefer an app-level override (isolated tests), else the process settings."""
    configured = getattr(request.app.state, "settings", None)
    if configured is not None:
        return configured
    # The procurement router is mounted into the shared API app, while the
    # isolated integration harness also mounts that router into a small app and
    # overrides the canonical settings dependency.  Resolve that override here
    # instead of bypassing it through a module-level settings call.
    override = request.app.dependency_overrides.get(get_settings)
    return override() if override is not None else get_settings()


SettingsDep = Annotated[Settings, Depends(get_settings_dep)]


class SupplierAccess:
    """The buyer's supplier identity. Never the requester's personal credential."""

    def __init__(self, settings: Settings, client: httpx.AsyncClient | None):
        token = settings.provider_service_identity.get_secret_value()
        if not token:
            raise ApprovalError(503, "procurement_service_identity_missing")
        self.client = client or httpx.AsyncClient()
        self.base_url = settings.mockcorp_url
        self.bearer = "Bearer " + token


async def get_supplier_access(request: Request, settings: SettingsDep, subject: SubjectDep):
    import hashlib
    import secrets

    token_hash = hashlib.sha256(
        settings.provider_service_identity.get_secret_value().encode()
    ).hexdigest()
    identity = next(
        (
            c
            for c in settings.auth_credentials
            if secrets.compare_digest(c.token_sha256, token_hash)
        ),
        None,
    )
    if (
        not identity
        or identity.tenant != subject.tenant
        or identity.role != "system_executor"
        or not identity.active
    ):
        raise ApprovalError(403, "procurement_supplier_tenant_mismatch")
    client = getattr(request.app.state, "supplier_client", None)
    if client is not None:
        timings.warning("supplier_client_reused=true")
        yield SupplierAccess(settings, client)
    else:
        started = perf_counter()
        async with httpx.AsyncClient() as client:
            timings.warning("supplier_client_construct_ms=%.2f", (perf_counter() - started) * 1000)
            yield SupplierAccess(settings, client)


SupplierDep = Annotated[SupplierAccess, Depends(get_supplier_access)]


@router.get("/catalog")
async def catalog(access: SupplierDep, subject: SubjectDep):
    items = await supplier.catalog(access.client, access.base_url, access.bearer)
    return {"items": [item.model_dump(mode="json") for item in items]}


@router.get("/capabilities")
async def capabilities(subject: SubjectDep, service: ApprovalDep):
    from core.memory.organization import ensure_active_member, managed_departments_for

    async with service.connection() as conn:
        member = await ensure_active_member(conn, subject)
        can_prepare = bool(
            member
            and await managed_departments_for(conn, subject)
            and (subject.has_role("hr") or (subject.has_role("team_lead") and member["is_lead"]))
        )
    return {
        "can_create": await service.permitted(subject, "approval.create"),
        "can_resolve": await service.permitted(subject, "approval.resolve"),
        "can_reconcile": await service.permitted(subject, "approval.reconcile"),
        "can_authorize_recovery": await service.permitted(subject, "recovery.authorize"),
        "can_read_account": await service.permitted(subject, "money.read_ledger"),
        "can_manage_threshold": await service.permitted(subject, "finance.policy.manage"),
        "can_prepare_onboarding_demand": can_prepare,
        "account_scope": "single_tenant_CNY_company_account",
    }


@router.get("/people")
async def people(
    subject: SubjectDep,
    service: ApprovalDep,
    include_mapping_version: Annotated[bool, Header()] = False,
):
    async with service.connection() as conn:
        member, rows = await intake.directory_people(conn, subject)
    return _people_view(member, rows, include_mapping_version=include_mapping_version)


def _people_view(member, rows, *, include_mapping_version=False):
    from core.tools.preview_auth import digest

    items = []
    for row in rows:
        item = {k: v for k, v in row.items() if k != "mappings" and v is not None}
        if include_mapping_version:
            item["mapping_version"] = digest(row["mappings"])
        items.append(item)
    return {"items": items, "department_id": (member or {}).get("department_id")}


_EMPLOYMENT_PERIOD = (
    "(now() AT TIME ZONE 'Asia/Shanghai')::date "
    "BETWEEN h.employment_start AND h.employment_end AS in_employment "
)


def _outside_employment(row):
    return row["status"] == "inactive" or row["in_employment"] is False


async def procurement_chat_directory(subject: SubjectDep, service: ApprovalDep):
    """Read the people view plus a complete, chat-only own-department employee scope."""
    identities: dict[str, PolicySubject | None] = {}
    for record in service.approver_candidates():
        if record.get("tenant") == subject.tenant:
            actor = record["id"]
            identities[actor] = (
                None if actor in identities else PolicySubject.model_validate(record)
            )

    current = identities.get(subject.id)
    if not subject.active or current is None or not current.active:
        raise ApprovalError(403, "subject_inactive")

    employee_ids = None
    async with service.connection() as conn:
        owns_transaction = conn.info.transaction_status == TransactionStatus.IDLE
        async with conn.transaction():
            if owns_transaction:
                await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            requester = await (
                await conn.execute(
                    f"SELECT m.department_id,h.status,{_EMPLOYMENT_PERIOD}"
                    "FROM org_members m LEFT JOIN hr_personnel_records h "
                    "ON h.tenant=m.tenant AND h.person_id=m.id WHERE m.tenant=%s AND m.id=%s",
                    (current.tenant, current.id),
                )
            ).fetchone()
            if requester:
                if _outside_employment(requester):
                    raise ApprovalError(403, "subject_inactive")
                current = current.model_copy(update={"department_id": requester["department_id"]})
            member, rows = await intake.directory_people(conn, current)
            if (
                requester
                and member
                and requester["status"] != "pending_confirmation"
                and current.has_role("hr", "team_lead")
            ):
                employee_ids = await _department_employee_ids(conn, current, rows, identities)

    if employee_ids is not None:
        from apps.api.workspace import PROCUREMENT_POLICY_UNAVAILABLE, procurement_create_decision

        decision = await procurement_create_decision(current, service)
        if decision.degraded:
            raise ApprovalError(503, PROCUREMENT_POLICY_UNAVAILABLE)
        if not decision.allow:
            employee_ids = None
    return {**_people_view(member, rows), "department_employee_ids": employee_ids}


async def _department_employee_ids(conn, subject, visible_rows, identities) -> list[str] | None:
    department = subject.department_id
    roster = await (
        await conn.execute(
            f"SELECT m.id,m.is_lead,h.status,{_EMPLOYMENT_PERIOD}"
            "FROM org_members m JOIN org_departments d "
            "ON d.tenant=m.tenant AND d.id=m.department_id AND d.active "
            "LEFT JOIN hr_personnel_records h ON h.tenant=m.tenant AND h.person_id=m.id "
            "WHERE m.tenant=%s AND m.department_id=%s AND m.active ORDER BY m.id",
            (subject.tenant, department),
        )
    ).fetchall()
    if not roster:
        return None

    accounts = {
        row["id"]: [mapping[1] for mapping in row["mappings"] if mapping[2] == department]
        for row in visible_rows
        if row["department_id"] == department
    }
    employees = []
    assigned_accounts = set()
    for row in roster:
        actor = row["id"]
        if actor == subject.id or row["is_lead"] or _outside_employment(row):
            continue
        identity = identities.get(actor)
        links = accounts.get(actor, [])
        if identity is None:
            # A mapped person of unknown role might belong to the requested group.
            if links:
                return None
            continue
        if not identity.active or identity.all_roles != ("employee",):
            continue
        if row["status"] == "pending_confirmation" or len(links) != 1:
            return None
        if links[0] in assigned_accounts:
            return None
        assigned_accounts.add(links[0])
        employees.append(actor)
    return employees


@router.get("/requests")
async def requests(subject: SubjectDep, service: ApprovalDep):
    return {
        "items": [
            r for r in await service.list(subject) if r.get("summary", {}).get("currency") == "CNY"
        ]
    }


@router.post("/requests/{request_id}/manual-close")
async def manual_close(
    request_id: str,
    body: ManualCloseRequest,
    subject: SubjectDep,
    service: ApprovalDep,
    key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=100)],
):
    from core.procurement.manual_closure import close

    return await close(service, subject, request_id, body.reason, key)


@router.post("/requests/{request_id}/late-receipts")
async def late_receipt(request_id: str, subject: SubjectDep, service: ApprovalDep):
    from core.procurement import late_receipts

    return await late_receipts.record(service, subject, request_id)


@router.post("/quote")
async def quote(body: intake.ProcurementLine, access: SupplierDep, subject: SubjectDep):
    started = perf_counter()
    value = await supplier.quote(
        access.client, access.base_url, access.bearer, body.item_id, body.quantity
    )
    if value.tenant != subject.tenant:
        raise ApprovalError(403, "procurement_quote_tenant_mismatch")
    timings.warning("supplier_quote_ms=%.2f", (perf_counter() - started) * 1000)
    return value.model_dump(mode="json")


@router.post("/requests")
async def submit(
    body: intake.ProcurementRequest,
    access: SupplierDep,
    subject: SubjectDep,
    service: ApprovalDep,
    creation_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=200)],
    correction_id: Annotated[str | None, Header(alias="Correction-Id")] = None,
):
    """Submit through the shared ApprovalService.

    P2 stage gates, the background worker, the audit chain and the recovery paths are
    reused as-is; procurement contributes a facts contract and a routing rule, not a
    second workflow engine.
    """
    await service.require(subject, "approval.create")

    async def prepare():
        _facts, context = await intake.resolve(
            service,
            subject,
            body.facts_for_storage(),
            client=access.client,
            base_url=access.base_url,
            bearer=access.bearer,
        )
        intake.verify_reported_total(body, context)
        return PreparedApproval(intake.snapshot_for(context), intake.plan_for(context))

    result = await service.create(
        body,
        subject,
        creation_key,
        prepare,
        replay_fingerprint=intake.initial_replay_fingerprint(body),
        correction_id=correction_id,
    )
    # Procurement clients use the business name `request_id`; the shared
    # approval service historically exposes the same value as `id`. Keep both
    # aliases at this API boundary without changing the shared contract.
    if isinstance(result, dict) and "id" in result and "request_id" not in result:
        result = {**result, "request_id": result["id"]}
    return result


async def _committed_attempt(conn, subject, initial_id, op_id):
    import hashlib

    async def lookup():
        row = await (
            await conn.execute(
                "SELECT * FROM approval_requests WHERE id=%s AND tenant=%s AND requester=%s",
                (initial_id, subject.tenant, subject.id),
            )
        ).fetchone()
        if row and row["snapshot"].get("procurement"):
            return row, None
        operation = await (
            await conn.execute(
                "SELECT * FROM procurement_operations WHERE id=%s AND tenant=%s AND requester=%s",
                (op_id, subject.tenant, subject.id),
            )
        ).fetchone()
        return None, operation

    row, operation = await lookup()
    if row or operation:
        return row, operation
    async with conn.transaction():
        # ApprovalService.create locks the initial request ID; revise/refund lock the op ID.
        initial_lock = int.from_bytes(hashlib.sha256(initial_id.encode()).digest()[:8], signed=True)
        cursor = await conn.execute(
            "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0)) AS acquired, "
            "pg_try_advisory_xact_lock(%s) AS initial_acquired",
            ("procurement-operation:" + op_id, initial_lock),
        )
        locks = await cursor.fetchone()
        if not (locks["acquired"] and locks["initial_acquired"]):
            raise ApprovalError(409, "procurement_attempt_in_progress")
        row, operation = await lookup()
        if not row and not operation:
            raise ApprovalError(404, "procurement_attempt_not_committed")
        return row, operation


@router.get("/attempts/{business_key}")
async def recover_attempt(
    business_key: str, subject: SubjectDep, service: ApprovalDep, correction_id: str | None = None
):
    """Read a committed operation by its original key; never prepare or execute."""
    import json
    from uuid import NAMESPACE_URL, uuid5

    from core.memory.organization import ensure_active_member
    from core.procurement.operations import operation_id

    await service.require(subject, "approval.create")
    if business_key.startswith("p7o:") or not 8 <= len(business_key) <= 200:
        raise ApprovalError(422, "invalid_business_key")
    initial_id = str(
        uuid5(
            NAMESPACE_URL,
            json.dumps(
                [
                    subject.tenant,
                    subject.id,
                    "p8c:" + uuid5(NAMESPACE_URL, business_key).hex
                    if correction_id
                    else business_key,
                ]
            ),
        )
    )
    op_id = operation_id(subject, business_key)
    async with service.connection() as conn:
        await ensure_active_member(conn, subject)
        row, operation = await _committed_attempt(conn, subject, initial_id, op_id)
        if row:
            await service.readable(row, subject, conn=conn)
            if (
                correction_id
                and not await (
                    await conn.execute(
                        "SELECT 1 FROM workspace_corrections WHERE id=%s AND "
                        "tenant=%s AND result_id=%s",
                        (correction_id, subject.tenant, initial_id),
                    )
                ).fetchone()
            ):
                raise ApprovalError(404, "procurement_attempt_not_committed")
            result_id = row["id"]
        else:
            if (
                correction_id
                and not await (
                    await conn.execute(
                        "SELECT 1 FROM workspace_corrections "
                        "WHERE id=%s AND tenant=%s AND result_id=%s",
                        (
                            correction_id,
                            subject.tenant,
                            operation["result_request_id"] or operation["manual_review_id"],
                        ),
                    )
                ).fetchone()
            ):
                raise ApprovalError(404, "procurement_attempt_not_committed")
            parent = await service.row(conn, operation["parent_request_id"], subject)
            await service.readable(parent, subject, conn=conn)
            result_id = operation["result_request_id"]
            if not result_id:
                review = await (
                    await conn.execute(
                        "SELECT * FROM procurement_manual_reviews WHERE id=%s AND tenant=%s",
                        (operation["manual_review_id"], subject.tenant),
                    )
                ).fetchone()
                return {**review, "next_action": "finance_verify_contract_and_supplier_proration"}
    return await service.get(str(result_id), subject)


@router.get("/available-licenses")
async def available_licenses(subject: SubjectDep, service: ApprovalDep):
    items, complete = await read_available_licenses(subject, service)
    return {"items": items, "complete": complete}


async def read_available_licenses(subject, service, *, item_id: str | None = None):
    """Shared read model with an explicit completeness signal for consultation."""
    started = perf_counter()
    from datetime import UTC, timedelta

    from core.memory.organization import ensure_active_member, managed_departments_for

    await service.require(subject, "approval.create")
    async with service.connection() as conn:
        # A conversation prepare already owns a transaction and may have taken row locks.
        standalone = conn.info.transaction_status == TransactionStatus.IDLE
        async with conn.transaction() if standalone else nullcontext():
            if standalone:
                await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            member = await ensure_active_member(conn, subject)
            if not member:
                raise ApprovalError(403, "procurement_org_membership_required")
            departments = {member["department_id"], *await managed_departments_for(conn, subject)}
            rows, usage = await intake.visible_license_stock(
                conn, subject.tenant, list(departments)
            )
    items = []
    complete = True
    for r in rows:
        order = r["value"]
        if not order:
            complete = False
            continue
        if item_id is not None and order.get("item") not in (None, item_id):
            continue
        from core.procurement.seat_capacity import refund_state

        if refund_state(order).blocked:
            continue
        if not order.get("purchased_at") or not r["has_seats"]:
            complete = False
            continue
        expires = datetime.fromisoformat(order["purchased_at"]) + timedelta(days=365)
        capacity = usage[r["id"]]
        free = intake.free_license_seats(order["quantity"], capacity)
        if free > 0 and expires > datetime.now(UTC):
            items.append(
                {
                    "order_id": order["id"],
                    "item_id": order["item"],
                    "available": free,
                    "department_id": r["department_id"],
                    "valid_until": expires.isoformat(),
                }
            )
    timings.warning("available_licenses_ms=%.2f", (perf_counter() - started) * 1000)
    return items, complete


@router.post("/requests/{request_id}/allocation-preview")
async def allocation_preview(
    request_id: str,
    body: intake.RevisionRequest,
    access: SupplierDep,
    subject: SubjectDep,
    service: ApprovalDep,
    correction_id: Annotated[str | None, Header(alias="Correction-Id")] = None,
):
    from core.procurement.operations import authorize_parent
    from core.procurement.paid_allocation import eligible_batch

    await service.require(subject, "approval.create")
    async with service.connection() as conn:
        parent = await service.row(conn, request_id, subject)
        await authorize_parent(
            service, conn, parent, subject, "revise", allocating=True, correction_id=correction_id
        )
        _, context, binding = await eligible_batch(conn, service, parent, subject, body)
        return {**intake.manifest(context), "allocation_review": binding}


@router.get("/requests/{request_id}/seat-rebinds")
async def seat_rebinds(request_id: str, subject: SubjectDep, service: ApprovalDep):
    return await seat_aftercare.list_cases(service, subject, request_id)


@router.get("/seat-rebinds/{case_id}")
async def seat_rebind_case(case_id: UUID, subject: SubjectDep, service: ApprovalDep):
    return await seat_aftercare.get_case(service, subject, str(case_id))


@router.post("/seat-rebinds/{case_id}")
async def review_seat_rebind_case(
    case_id: UUID,
    body: seat_aftercare.AssetReview,
    subject: SubjectDep,
    service: ApprovalDep,
    inventory: InventoryDep,
    request: Request,
    key: Annotated[UUID | None, Header(alias="Idempotency-Key")] = None,
):
    if body.preview:
        return await seat_aftercare.preview_case(
            service, inventory, subject, str(case_id), request.headers.get("authorization", "")
        )
    if key is None:
        raise ApprovalError(422, "seat_rebind_idempotency_key_required")
    return await seat_aftercare.submit_case(
        service, inventory, subject, str(case_id), str(key), body.confirmation
    )


@router.post("/requests/{request_id}/allocation-check")
async def allocation_check(
    request_id: str,
    access: SupplierDep,
    settings: SettingsDep,
    subject: SubjectDep,
    service: ApprovalDep,
):
    from core.procurement.allocation_verification import verify
    from core.tools.gateway import HttpToolGateway
    from core.tools.grant import CallAuthorizer

    authorizer = CallAuthorizer(settings.provider_grant_secret.get_secret_value())
    if settings.mockcorp_transport == "mcp_stdio":
        from core.tools.mcp_gateway import McpToolGateway

        gateway = McpToolGateway(
            settings,
            access.bearer,
            authorizer=authorizer,
            tenant=subject.tenant,
            request_id=request_id,
        )
    else:
        gateway = HttpToolGateway(
            access.base_url,
            access.bearer,
            client=access.client,
            authorizer=authorizer,
        )
    return await verify(service, subject, request_id, gateway)


@router.post("/requests/{request_id}/revise")
async def revise(
    request_id: str,
    body: intake.RevisionRequest,
    access: SupplierDep,
    subject: SubjectDep,
    service: ApprovalDep,
    creation_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=100)],
    correction_id: Annotated[str | None, Header(alias="Correction-Id")] = None,
):
    from core.procurement.operations import execute

    async def prepare(source_revision):
        if not source_revision["orders"] and not source_revision["seats"]:
            source_revision = None
        _facts, context = await intake.resolve(
            service,
            subject,
            body.facts_for_storage(),
            client=access.client,
            base_url=access.base_url,
            bearer=access.bearer,
            source_revision=source_revision,
        )
        intake.verify_reported_total(body, context)
        return PreparedApproval(intake.snapshot_for(context), intake.plan_for(context))

    return await execute(
        service,
        subject,
        request_id,
        creation_key,
        "revise",
        body,
        prepare=prepare,
        correction_id=correction_id,
    )


@router.post("/requests/{request_id}/refunds")
async def request_refund(
    request_id: str,
    body: refunds.RefundRequest,
    subject: SubjectDep,
    service: ApprovalDep,
    creation_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=100)],
    correction_id: Annotated[str | None, Header(alias="Correction-Id")] = None,
):
    from core.procurement.operations import execute

    return await execute(
        service, subject, request_id, creation_key, "refund", body, correction_id=correction_id
    )


@router.post("/manual-reviews/{review_id}/resolve")
async def resolve_manual_review(
    review_id: str,
    body: seat_refund_reviews.ResolveReview,
    subject: SubjectDep,
    service: ApprovalDep,
    key: Annotated[UUID, Header(alias="Idempotency-Key")],
):
    return await seat_refund_reviews.resolve(service, subject, review_id, key, body)


@router.get("/requests/{request_id}/manual-reviews")
async def manual_reviews(request_id: str, subject: SubjectDep, service: ApprovalDep):
    async with service.connection() as conn:
        row = await service.row(conn, request_id, subject)
        await service.readable(row, subject, conn=conn)
        return {
            "items": await (
                await conn.execute(
                    "SELECT "
                    "id,order_id,amount_cents,owner_id,reason,business_reason,status,created_at,"
                    "version,decision_actor,decision_at,decision_reason,approved_cents,execution_request_id"
                    " "
                    "FROM procurement_manual_reviews WHERE tenant=%s AND request_id=%s ORDER BY"
                    " created_at,id",
                    (subject.tenant, request_id),
                )
            ).fetchall()
        }


@router.get("/requests/{request_id}/seat-refunds")
async def seat_refunds_for_request(request_id: str, subject: SubjectDep, service: ApprovalDep):
    from core.procurement.seat_refund_workflow import request_projection

    return await request_projection(service, subject, request_id)


async def _read_ledger(access: SupplierAccess, *, after_id: int = 0, limit: int = 100):
    try:
        return await supplier.ledger(
            access.client, access.base_url, access.bearer, after_id=after_id, limit=limit
        )
    except httpx.TransportError as exc:
        raise ApprovalError(503, "procurement_ledger_unavailable") from exc


@router.get("/account")
async def account(access: SupplierDep, subject: SubjectDep, service: ApprovalDep):
    await service.require(subject, "money.read_ledger")
    page = await _read_ledger(access)
    if page.state_balance_cents is None:
        raise ApprovalError(503, "procurement_account_not_initialized")
    balance = page.state_balance_cents
    return supplier.AccountView(
        balance_cents=balance,
        available_balance_cents=balance,
        journal_total_cents=page.journal_total_cents,
        entry_count=page.entry_count,
        reconciled=page.journal_total_cents == balance,
    ).model_dump(mode="json")


@router.get("/ledger")
async def ledger(
    access: SupplierDep,
    subject: SubjectDep,
    service: ApprovalDep,
    after_id: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
):
    await service.require(subject, "money.read_ledger")
    return (await _read_ledger(access, after_id=after_id, limit=limit)).model_dump(mode="json")


@router.get("/threshold")
async def threshold(subject: SubjectDep, service: ApprovalDep):
    async with service.connection() as conn:
        cents, version = await threshold_policy.current_threshold(conn, subject.tenant)
        return {
            "policy_version": version,
            "threshold_cents": cents,
            "history": await threshold_policy.history(conn, subject.tenant),
        }


@router.post("/threshold")
async def publish_threshold(body: ThresholdWrite, subject: SubjectDep, service: ApprovalDep):
    # Capability check stays in OPA so the rule has a single home.
    await service.require(subject, "finance.policy.manage")
    async with service.connection() as conn, conn.transaction():
        published = await threshold_policy.publish_threshold(
            conn,
            subject.tenant,
            threshold_cents=body.threshold_cents,
            reason=body.reason,
            actor=subject.id,
            effective_from=body.effective_from,
        )
        await service.audit.append(
            conn,
            subject.tenant,
            "user:" + subject.id,
            "finance.policy.manage",
            {
                "threshold_cents": body.threshold_cents,
                "policy_version": published["policy_version"],
                "reason": body.reason,
            },
        )
    return published
