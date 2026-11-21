"""MockCorp HTTP 契约：4 个系统、13 个写操作，所有写入走同一事务执行入口。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Annotated

import psycopg
from core.db.pools import supplier_pool
from core.graph.contracts import Plan
from core.tools.grant import CallAuthorizer, GrantError
from core.tools.preview_auth import HEADER as PREVIEW_HEADER
from core.tools.preview_auth import PreviewSigner
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from apps.api.auth import SubjectDep
from apps.api.settings import Settings, get_settings
from apps.mockcorp.authorized_preview import authorized_preview
from apps.mockcorp.domain import COLLECTIONS
from apps.mockcorp.inventory import router as inventory_router
from apps.mockcorp.models import (
    AssignTickets,
    BindSeat,
    CompensationRequest,
    CreateMailbox,
    CreateOrder,
    CreateProject,
    CreateRepo,
    CreateTicket,
    CreateUser,
    Input,
    InviteMember,
    MockSettings,
    Refund,
    ResetPassword,
    SetPermission,
)
from apps.mockcorp.procurement import (
    CATALOG,
    QuoteConfirmation,
    QuoteRequest,
    available_inventory,
    catalog,
    issue_quote,
    verify_quote,
)
from apps.mockcorp.reconciliation import router as reconciliation_router
from apps.mockcorp.service import MockCorp
from apps.mockcorp.sessions import router as sessions_router
from apps.mockcorp.store import PostgresStore, Store

# 允许个人凭证调用 read-only 检查入口的角色；写入口一律只认受限服务身份。
WRITE_SERVICE_ROLES = {"system_executor"}
PERSONAL_READ_ROLES = {
    "admin",
    "team_lead",
    "security_admin",
    "employee",
    "hr",
    "finance",
    "intern",
}


class Options:
    def __init__(
        self,
        dry_run: bool = False,
        fault: Annotated[str | None, Query(max_length=50)] = None,
        key: Annotated[
            str | None, Header(alias="Idempotency-Key", pattern=r"^[A-Za-z0-9._:-]{1,200}$")
        ] = None,
    ):
        self.dry_run = dry_run
        self.fault = fault
        self.key = key


OptionsDep = Annotated[Options, Depends()]


def get_service(request: Request) -> MockCorp:
    return request.app.state.mockcorp


ServiceDep = Annotated[MockCorp, Depends(get_service)]


def require_write_service(subject) -> None:
    """写入口不接受个人员工凭证：只有受限服务身份可以改业务数据。"""
    if subject.role not in WRITE_SERVICE_ROLES:
        raise HTTPException(status_code=403, detail="provider_write_requires_service_identity")


def require_personal_read(subject) -> None:
    """检查类读取只对租户内的已登记角色开放；未知角色/无角色一律拒绝。"""
    if subject.role not in PERSONAL_READ_ROLES:
        raise HTTPException(status_code=403, detail="provider_read_not_permitted")


def require_supplier_read(subject) -> None:
    """Allow bounded procurement reads for the configured supplier identity.

    The buyer asks the supplier for catalog, quotes and its own ledger using the
    server-side service credential. This is a read contract only; all writes still
    require a per-call execution grant and the supplier role check.
    """
    if subject.role == "system_executor":
        return
    require_personal_read(subject)


def require_tenant_inspection(subject) -> None:
    if subject.has_role("admin"):
        return
    if subject.has_role("security_admin") and "provider.inspect_tenant" in subject.capabilities:
        return
    raise HTTPException(403, "provider_inspection_not_permitted")


def call_authorizer(request: Request) -> CallAuthorizer:
    return request.app.state.call_authorizer


def verify_call_authorization(request: Request, subject, operation, payload: dict):
    """写调用必须携带绑定到本次具体调用的授权；dry-run 也一样。"""
    token = request.headers.get("X-Caseflow-Call-Authorization", "")
    if not token:
        raise HTTPException(status_code=403, detail="call_authorization_required")
    authorizer: CallAuthorizer = request.app.state.call_authorizer
    try:
        call = authorizer.verify(
            token,
            tenant=subject.tenant,
            operation=operation,
            arguments=payload,
            idempotency_key=request.headers.get("Idempotency-Key"),
        )
        store = request.app.state.mockcorp.store
        if isinstance(store, PostgresStore):
            from core.tools.provider_auth import validate_provider_call

            validate_provider_call(
                store,
                get_settings(),
                subject,
                call,
                operation,
                payload,
                request.headers.get("Idempotency-Key"),
            )
    except GrantError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    return call


def write(service, subject, options, operation, body, request, **path) -> JSONResponse:
    require_write_service(subject)
    payload = body.model_dump(mode="json")
    if isinstance(body, ResetPassword):
        # SecretStr 的序列化掩码不能用于请求摘要：不同密码必须产生不同指纹。
        payload["new_password"] = body.new_password.get_secret_value()
    bound = {**payload, **path}
    call = verify_call_authorization(request, subject, operation, bound)
    from core.tools.stage_provider import commit_guard

    guard = (
        commit_guard(get_settings(), subject, call, operation)
        if isinstance(service.store, PostgresStore)
        else None
    )
    reply = service.execute(
        subject.tenant,
        operation,
        bound,
        key=options.key,
        dry_run=options.dry_run,
        fault=options.fault,
        actor=subject.id,
        transaction_guard=guard,
    )
    return JSONResponse(reply.body, status_code=reply.status, headers=reply.headers)


def resolve_grant_secret(config: MockSettings, settings: Settings | None = None) -> str:
    """Resolve MockCorp grant/preview/quote secret consistently.

    Prefer MOCKCORP_PROVIDER_GRANT_SECRET when explicitly configured; otherwise
    fall back to PROVIDER_GRANT_SECRET so HTTP quote and preview cannot drift.
    """
    secret = config.provider_grant_secret.get_secret_value()
    if secret:
        return secret
    if settings is not None:
        return settings.provider_grant_secret.get_secret_value()
    return ""


def _require_quote_secret(config: MockSettings, settings: Settings) -> str:
    secret = resolve_grant_secret(config, settings)
    if not secret:
        raise HTTPException(503, "quote_secret_not_configured")
    return secret


def create_app(store: Store | None = None, settings: MockSettings | None = None) -> FastAPI:
    config = settings or MockSettings()

    @asynccontextmanager
    async def lifespan(app):
        app.state.call_authorizer = CallAuthorizer(resolve_grant_secret(config, get_settings()))
        if store is not None:
            yield
        else:
            url = get_settings().database_url
            with supplier_pool(url) as pool:
                app.state.mockcorp = MockCorp(PostgresStore(url, config, pool=pool), config)
                yield

    app = FastAPI(
        title="MockCorp API",
        version="0.2.0",
        description="仅供虚构数据演示与故障评测",
        lifespan=lifespan,
    )
    app.state.call_authorizer = CallAuthorizer(resolve_grant_secret(config, get_settings()))
    if store is not None:
        app.state.mockcorp = MockCorp(store, config)
    app.include_router(reconciliation_router)
    app.include_router(inventory_router)
    app.include_router(sessions_router)

    @app.post("/v1/execution-receipts", tags=["inspection"])
    def execution_receipt(body: dict, subject: SubjectDep, request: Request, service: ServiceDep):
        require_write_service(subject)
        try:
            call = request.app.state.call_authorizer.verify(
                request.headers.get("X-Caseflow-Call-Authorization", ""),
                tenant=subject.tenant,
                operation="execution.receipt",
                arguments=body,
            )
            if not isinstance(service.store, PostgresStore):
                raise GrantError(503, "persistent_receipt_store_required")
            from core.tools.stage_provider import read_stage_receipt

            return read_stage_receipt(service.store, get_settings(), subject, call, body)
        except GrantError as exc:
            raise HTTPException(exc.status, exc.detail) from exc

    @app.exception_handler(psycopg.Error)
    def database_error(request: Request, exc: psycopg.Error):
        return JSONResponse(
            {"error": {"code": "database_unavailable", "retryable": True}}, status_code=503
        )

    @app.get("/healthz")
    def health(service: ServiceDep):
        service.store.health()
        return {"status": "ok", "service": "mockcorp"}

    @app.get("/v1/state", tags=["inspection"])
    def state(subject: SubjectDep, service: ServiceDep):
        require_tenant_inspection(subject)
        return service.store.snapshot(subject.tenant)

    @app.post("/v1/preview", tags=["preview"])
    def preview(
        body: Plan,
        subject: SubjectDep,
        service: ServiceDep,
        request: Request,
        settings: Annotated[Settings, Depends(get_settings)],
    ):
        """Independent read authorization is required even though no write occurs."""
        require_personal_read(subject)
        try:
            public = authorized_preview(
                service.store,
                settings,
                PreviewSigner(resolve_grant_secret(config, settings)),
                request.headers.get(PREVIEW_HEADER, ""),
                subject,
                body,
            )
        except GrantError as exc:
            raise HTTPException(exc.status, exc.detail) from exc
        return JSONResponse(public)

    @app.get("/v1/money/catalog", tags=["money"])
    def money_catalog(subject: SubjectDep):
        """Price list. Reads are not a purchase consent; a quote is still required."""
        require_supplier_read(subject)
        return {"currency": "CNY", "items": catalog()}

    @app.post("/v1/money/quotes", tags=["money"])
    def money_quote(
        body: QuoteRequest,
        subject: SubjectDep,
        service: ServiceDep,
        settings: Annotated[Settings, Depends(get_settings)],
    ):
        """Signed, expiring price for one item and quantity, bound to this tenant."""
        require_supplier_read(subject)
        secret = _require_quote_secret(config, settings)
        try:
            value = issue_quote(secret, subject.tenant, body.item_id, body.quantity)
            value["available_seats"] = available_inventory(
                service.store.snapshot(subject.tenant), body.item_id
            )
            return value
        except KeyError as exc:
            raise HTTPException(404, "catalog_item_unknown") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/v1/money/quotes/confirm", tags=["money"])
    def confirm_quote(
        body: QuoteConfirmation,
        subject: SubjectDep,
        service: ServiceDep,
        settings: Annotated[Settings, Depends(get_settings)],
    ):
        require_supplier_read(subject)
        secret = _require_quote_secret(config, settings)
        try:
            payload = verify_quote(secret, body.quote, subject.tenant)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        from datetime import UTC, datetime

        item = CATALOG[payload["item_id"]]
        return {
            **payload,
            "name": item["name"],
            "vendor": item["vendor"],
            "currency": "CNY",
            "quote": body.quote,
            "available_seats": available_inventory(
                service.store.snapshot(subject.tenant), payload["item_id"]
            ),
            "valid_until": datetime.fromtimestamp(payload["expires_at"], UTC).isoformat(),
        }

    @app.get("/v1/money/ledger", tags=["money"])
    def money_ledger(
        subject: SubjectDep,
        service: ServiceDep,
        after_id: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=200)] = 100,
    ):
        """Append-only journal for this tenant. Finance-level read, not the employee view."""
        require_supplier_read(subject)
        if subject.role != "system_executor":
            require_tenant_inspection(subject)
        if not isinstance(service.store, PostgresStore):
            raise HTTPException(503, "persistent_ledger_store_required")
        return service.store.ledger(subject.tenant, after_id=after_id, limit=limit)

    @app.get("/v1/oplog", tags=["inspection"])
    def oplog(
        subject: SubjectDep,
        service: ServiceDep,
        after_id: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ):
        """本租户的操作日志，按 id 升序。after_id 是增量游标，可反复拉取。

        这是**供给方视角**的事实记录：Agent 说自己做了什么，可以拿这里交叉核对。
        只有安全管理员/管理员（审计职责）可以读全量流水。
        """
        require_tenant_inspection(subject)
        return service.store.oplog(subject.tenant, after_id=after_id, limit=limit)

    @app.post("/v1/compensations", tags=["compensation"])
    def undo(
        body: CompensationRequest,
        request: Request,
        subject: SubjectDep,
        options: OptionsDep,
        service: ServiceDep,
    ):
        require_write_service(subject)
        verify_call_authorization(
            request,
            subject,
            "saga.compensate",
            {"source_key": body.source_key, "operation": body.operation},
        )
        reply = service.compensate(
            subject.tenant,
            body.source_key,
            body.operation,
            key=options.key,
            actor=subject.id,
            fault=options.fault,
            dry_run=options.dry_run,
        )
        return JSONResponse(reply.body, status_code=reply.status, headers=reply.headers)

    @app.get("/v1/{system}/{collection}", tags=["inspection"])
    def listing(system: str, collection: str, subject: SubjectDep, service: ServiceDep):
        require_tenant_inspection(subject)
        if collection not in COLLECTIONS.get(system, ()):
            raise HTTPException(404, "unknown_collection")
        snapshot = service.store.snapshot(subject.tenant)
        return {"items": list(snapshot[collection].values())}

    @app.get("/v1/{system}/{collection}/{resource_id}", tags=["inspection"])
    def resource(
        system: str, collection: str, resource_id: str, subject: SubjectDep, service: ServiceDep
    ):
        require_tenant_inspection(subject)
        if collection not in COLLECTIONS.get(system, ()):
            raise HTTPException(404, "unknown_collection")
        result = service.store.snapshot(subject.tenant)[collection].get(resource_id)
        if result is None:
            raise HTTPException(404, "resource_not_found")
        return result

    @app.post("/v1/identity/users", tags=["identity"])
    def create_user(
        body: CreateUser,
        request: Request,
        subject: SubjectDep,
        options: OptionsDep,
        service: ServiceDep,
    ):
        return write(service, subject, options, "identity.create_user", body, request)

    @app.post("/v1/identity/mailboxes", tags=["identity"])
    def create_mailbox(
        body: CreateMailbox,
        request: Request,
        subject: SubjectDep,
        options: OptionsDep,
        service: ServiceDep,
    ):
        return write(service, subject, options, "identity.create_mailbox", body, request)

    @app.post("/v1/identity/users/{user_id}/password", tags=["identity"])
    def password(
        user_id: str,
        body: ResetPassword,
        request: Request,
        subject: SubjectDep,
        options: OptionsDep,
        service: ServiceDep,
    ):
        return write(
            service, subject, options, "identity.reset_password", body, request, user_id=user_id
        )

    @app.post("/v1/identity/users/{user_id}/disable", tags=["identity"])
    def disable(
        user_id: str,
        body: Input,
        request: Request,
        subject: SubjectDep,
        options: OptionsDep,
        service: ServiceDep,
    ):
        return write(
            service, subject, options, "identity.disable_user", body, request, user_id=user_id
        )

    @app.post("/v1/code/repos", tags=["code"])
    def create_repo(
        body: CreateRepo,
        request: Request,
        subject: SubjectDep,
        options: OptionsDep,
        service: ServiceDep,
    ):
        return write(service, subject, options, "code.create_repo", body, request)

    @app.post("/v1/code/repos/{repo_id}/members", tags=["code"])
    def invite(
        repo_id: str,
        body: InviteMember,
        request: Request,
        subject: SubjectDep,
        options: OptionsDep,
        service: ServiceDep,
    ):
        return write(
            service, subject, options, "code.invite_member", body, request, repo_id=repo_id
        )

    @app.patch("/v1/code/repos/{repo_id}/members/{user_id}", tags=["code"])
    def permission(
        repo_id: str,
        user_id: str,
        body: SetPermission,
        request: Request,
        subject: SubjectDep,
        options: OptionsDep,
        service: ServiceDep,
    ):
        return write(
            service,
            subject,
            options,
            "code.set_permission",
            body,
            request,
            repo_id=repo_id,
            user_id=user_id,
        )

    @app.post("/v1/ticket/projects", tags=["ticket"])
    def create_project(
        body: CreateProject,
        request: Request,
        subject: SubjectDep,
        options: OptionsDep,
        service: ServiceDep,
    ):
        return write(service, subject, options, "ticket.create_project", body, request)

    @app.post("/v1/ticket/tickets", tags=["ticket"])
    def create_ticket(
        body: CreateTicket,
        request: Request,
        subject: SubjectDep,
        options: OptionsDep,
        service: ServiceDep,
    ):
        return write(service, subject, options, "ticket.create_ticket", body, request)

    @app.post("/v1/ticket/tickets/assign", tags=["ticket"])
    def assign(
        body: AssignTickets,
        request: Request,
        subject: SubjectDep,
        options: OptionsDep,
        service: ServiceDep,
    ):
        return write(service, subject, options, "ticket.assign_tickets", body, request)

    @app.post("/v1/money/orders", tags=["money"])
    def order(
        body: CreateOrder,
        request: Request,
        subject: SubjectDep,
        options: OptionsDep,
        service: ServiceDep,
    ):
        return write(service, subject, options, "money.create_order", body, request)

    @app.post("/v1/money/seats", tags=["money"])
    def seat(
        body: BindSeat,
        request: Request,
        subject: SubjectDep,
        options: OptionsDep,
        service: ServiceDep,
    ):
        return write(service, subject, options, "money.bind_seat", body, request)

    @app.post("/v1/money/refunds", tags=["money"])
    def refund(
        body: Refund,
        request: Request,
        subject: SubjectDep,
        options: OptionsDep,
        service: ServiceDep,
    ):
        return write(service, subject, options, "money.refund", body, request)

    return app


app = create_app()
