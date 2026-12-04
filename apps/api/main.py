"""CaseFlow API。

W1：`/healthz` + 一条**受策略门保护**的写动作入口 `/v1/actions/execute`。
W4：`/v1/guardrails/check` —— 输入护栏流水线（注入检测 → PII → 意图 → 槽位）。
    护栏的结论只用来说明"这句话能不能进规划"，**不在这里做授权**；
    越权与数据外泄只作为 risk 标签交给下游策略层。

刻意不做的事：不在这一层做权限判断。API 层只做鉴权（你是谁），
授权（你能不能做）永远交给 OPA，避免两处逻辑各自演化。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date
from typing import Annotated

import httpx
from core.db.pools import approval_pool
from core.graph.approval_service import ApprovalError, ApprovalService
from core.graph.onboarding import PlanningRequest
from core.graph.providers import FallbackInterpreter
from core.graph.workflow import HttpPreviewClient, build_planning_graph
from core.guardrails.pipeline import Guardrails
from core.jobs.service import BackgroundJobs
from core.memory.recall import RecallInterpreter
from core.obs.runtime import Runtime
from core.policy.opa_client import PolicyClient, PolicyQuery, PolicyResource, PolicySubject
from core.tools.grant import CallAuthorizer
from core.tools.payload import PlanCipher
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from apps.api.access_lifecycle import router as lifecycle_router
from apps.api.approvals import WEB_DIST
from apps.api.approvals import router as approval_router
from apps.api.assets import router as asset_router
from apps.api.assistant import router as assistant_router
from apps.api.assistant import routing_router as assistant_routing_router
from apps.api.auth import SubjectDep
from apps.api.evals import router as eval_router
from apps.api.memory import MemoryDep
from apps.api.memory import router as memory_router
from apps.api.onboarding import router as onboarding_router
from apps.api.personnel import router as personnel_router
from apps.api.policies import router as policy_router
from apps.api.procurement import router as procurement_router
from apps.api.procurement_inquiries import router as procurement_inquiry_router
from apps.api.procurement_workspace_drafts import router as procurement_workspace_router
from apps.api.reconciliation import router as reconciliation_router
from apps.api.settings import Settings, get_settings
from apps.api.traces import router as trace_router
from apps.api.workspace import router as workspace_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    from contextlib import AsyncExitStack

    from core.rag.embedder import make_online_embedder
    from core.rag.store import PolicyStore

    settings = get_settings()
    app.state.policy_store = None
    async with AsyncExitStack() as resources:
        app.state.observability = Runtime(settings)
        resources.push_async_callback(app.state.observability.close)
        app.state.policy = PolicyClient(base_url=settings.opa_url, timeout=settings.opa_timeout_s)
        resources.push_async_callback(app.state.policy.aclose)
        pool = approval_pool(settings.database_url)
        resources.push_async_callback(pool.close)
        app.state.approvals = ApprovalService(
            settings.database_url,
            app.state.policy,
            settings.approval_ttl_hours,
            cipher=PlanCipher(settings.execution_encryption_key.get_secret_value())
            if settings.execution_encryption_key.get_secret_value()
            else None,
            pool=pool,
            approvers_provider=_approver_candidates,
            settings_provider=get_settings,
        )
        app.state.approvals.background_jobs = app.state.background_jobs = BackgroundJobs(
            app.state.approvals,
            Settings,
            authorizer=CallAuthorizer(settings.provider_grant_secret.get_secret_value()),
            service_identity=settings.provider_service_identity.get_secret_value() or None,
        )
        await pool.open()
        embedder = make_online_embedder()
        if embedder is not None:
            resources.callback(embedder.close)
        policy_store = PolicyStore(settings.database_url, embedder)
        resources.push_async_callback(policy_store.close)
        await policy_store.open()
        app.state.policy_store = policy_store
        try:
            async with (
                httpx.AsyncClient(follow_redirects=False, trust_env=False) as supplier_client,
                httpx.AsyncClient(
                    follow_redirects=False, trust_env=False
                ) as assistant_model_client,
            ):
                app.state.supplier_client = supplier_client
                app.state.assistant_model_client = assistant_model_client
                yield
        finally:
            app.state.supplier_client = None
            app.state.assistant_model_client = None
            app.state.policy_store = None


def _approver_candidates():
    """可信审批人候选：来自服务端凭证配置，用于 pending_assignment 判定。

    只暴露判定需要的最小字段（id/roles/capabilities/额度/在职），不返回访问码。
    """
    return [
        {
            "id": identity.user_id,
            "tenant": identity.tenant,
            "role": identity.role,
            "roles": list(identity.roles),
            "department_id": identity.department_id,
            "managed_departments": list(identity.managed_departments),
            "capabilities": list(identity.capabilities),
            "approval_limit_cents": identity.approval_limit_cents,
            "active": identity.active,
        }
        for identity in get_settings().auth_credentials
    ]


app = FastAPI(
    title="CaseFlow API",
    version="0.1.0",
    description="企业办事与审批 Agent —— 写操作平面",
    lifespan=lifespan,
)
app.include_router(approval_router)
app.include_router(memory_router)
app.include_router(trace_router)
app.include_router(reconciliation_router)
app.include_router(policy_router)
app.include_router(eval_router)
app.include_router(asset_router)
app.include_router(lifecycle_router)
app.include_router(onboarding_router)
app.include_router(personnel_router)
app.include_router(procurement_router)
app.include_router(procurement_inquiry_router)
app.include_router(procurement_workspace_router)
app.include_router(workspace_router)
app.include_router(assistant_router)
app.include_router(assistant_routing_router)
app.mount(
    "/approval-assets",
    StaticFiles(directory=WEB_DIST, check_dir=False),
    name="approval-assets",
)


@app.exception_handler(ApprovalError)
async def approval_error(request: Request, exc: ApprovalError):
    return JSONResponse(status_code=exc.status, content={"detail": exc.detail})


def get_policy_client(request: Request) -> PolicyClient:
    return request.app.state.policy


PolicyDep = Annotated[PolicyClient, Depends(get_policy_client)]


def get_preview_client(request: Request) -> HttpPreviewClient:
    # 转发已经验证过的调用者 Bearer；不接受请求体里的 tenant 或另一份工具凭据。
    settings = get_settings()
    if settings.mockcorp_transport == "mcp_stdio":
        from core.tools.mcp_gateway import preview_client

        return preview_client(settings, request.headers["authorization"])
    return HttpPreviewClient(
        settings.mockcorp_url,
        request.headers["authorization"],
        getattr(request.app.state, "supplier_client", None),
    )


PreviewDep = Annotated[HttpPreviewClient, Depends(get_preview_client)]

# 护栏是无状态纯函数集合，进程级单例即可（不依赖 lifespan，测试不必构造上下文）。
guardrails = Guardrails()


class ActionRequest(BaseModel):
    """W1 策略探针契约；W7 正式执行使用独立的已批准计划入口。"""

    model_config = ConfigDict(extra="forbid")

    action: str = Field(description="命名空间动作，如 code.invite_member")
    resource_type: str = Field(description="资源类型，如 repo / account / order")
    resource_id: str | None = None

    def to_query(self, subject: PolicySubject) -> PolicyQuery:
        return PolicyQuery(
            subject=subject,
            action=self.action,
            resource=PolicyResource(type=self.resource_type, id=self.resource_id),
        )


async def _check_readiness(request: Request) -> tuple[int, dict[str, str]]:
    import logging

    import psycopg

    from apps.api.auth import _classify_directory_error

    settings = get_settings()
    base = {"service": "caseflow-api", "env": settings.env}
    approvals = getattr(request.app.state, "approvals", None)
    if approvals is None:
        return status.HTTP_503_SERVICE_UNAVAILABLE, {
            "status": "unavailable",
            **base,
            "database": "unavailable",
            "directory": "unavailable",
            "reason": "approvals_not_initialized",
        }
    database_status = "unavailable"
    try:
        async with approvals.connection() as conn:
            await (await conn.execute("SELECT 1")).fetchone()
            database_status = "ok"
            await (await conn.execute("SELECT 1 FROM org_members LIMIT 1")).fetchone()
    except psycopg.Error as exc:
        category = _classify_directory_error(exc)
        logging.getLogger("caseflow.health").warning(
            "readiness_check_failed category=%s cause=%s sqlstate=%s",
            category,
            type(exc).__name__,
            getattr(exc, "sqlstate", None),
        )
        return status.HTTP_503_SERVICE_UNAVAILABLE, {
            "status": "unavailable",
            **base,
            "database": database_status,
            "directory": "unavailable",
            "reason": category,
        }
    return status.HTTP_200_OK, {
        "status": "ok",
        **base,
        "database": "ok",
        "directory": "ok",
    }


@app.get("/healthz", tags=["ops"])
async def healthz(request: Request, check_dependencies: bool = False):
    if check_dependencies:
        code, body = await _check_readiness(request)
        return JSONResponse(status_code=code, content=body)
    settings = get_settings()
    return {"status": "ok", "service": "caseflow-api", "env": settings.env}


@app.get("/readyz", tags=["ops"])
async def readyz(request: Request):
    code, body = await _check_readiness(request)
    return JSONResponse(status_code=code, content=body)


@app.post("/v1/policy/check", tags=["policy"])
async def policy_check(req: ActionRequest, policy: PolicyDep, subject: SubjectDep) -> dict:
    """只问策略，不执行 —— 调试和前端预览用。"""
    decision = await policy.authorize(req.to_query(subject))
    return decision.model_dump()


class GuardrailRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=4000, description="用户本轮的原始输入")
    today: date = Field(description="参照日期，由调用方给出（可复现的回放/评测需要它）")
    slots: dict[str, object] | None = Field(
        default=None, description="上一轮已确认的槽位，用于追问后合并"
    )


@app.post("/v1/guardrails/check", tags=["guardrails"])
async def guardrails_check(req: GuardrailRequest, subject: SubjectDep) -> dict:
    """输入护栏：返回处置结论与逐层证据。

    注意返回里 `masked_text` 是脱敏后的文本；PII 真实值只在进程内存的 vault 里，
    不会出现在响应中。
    """
    result = guardrails.check(req.text, today=req.today, existing_slots=req.slots)
    payload = result.model_dump()
    payload["subject"] = {"id": subject.id, "role": subject.role}
    return payload


@app.post("/v1/actions/execute", tags=["actions"])
async def execute_action(req: ActionRequest, policy: PolicyDep, subject: SubjectDep) -> dict:
    """受策略门保护的写操作入口：先问 OPA，再谈执行。"""
    decision = await policy.authorize(req.to_query(subject))
    if not decision.allow:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "reason": decision.reason,
                "degraded": decision.degraded,
                "policy": "caseflow.authz",
            },
        )
    # 无审批单的旧探针不执行；W7 的正式入口绑定不可变审批快照。
    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail={
            "reason": decision.reason,
            "message": "请通过 /v1/approval-requests/{id}/execute 执行已批准的计划",
        },
    )


@app.post("/v1/plans/preview", tags=["planning"])
async def plans_preview(
    req: PlanningRequest,
    request: Request,
    subject: SubjectDep,
    policy: PolicyDep,
    preview: PreviewDep,
    memory: MemoryDep,
) -> dict:
    """W5：追问或生成 DAG 并预演，成功也只返回 awaiting_approval，不执行写操作。"""
    from core.tools.preview_auth import PreviewAuthority

    authority = PreviewAuthority(
        memory.approvals, get_settings().provider_grant_secret.get_secret_value()
    )
    from core.access_lifecycle.personnel import route_intake
    from core.graph.onboarding_p5 import resolve_request

    intake = await route_intake(memory.approvals, subject, req)
    if intake is not None:
        return intake

    from core.procurement.narrative_intake import route_intake as route_procurement

    intake = await route_procurement(memory.approvals, subject, req)
    if intake is not None:
        return intake

    from core.graph.onboarding_continuation import prepare_plan

    correction_id = request.headers.get("Correction-Id")
    resolved, onboarding_context = await resolve_request(
        memory.approvals, subject, req, correction_id=correction_id
    )
    captured = []
    continuation_metadata = {}
    graph = build_planning_graph(
        resolved,
        subject,
        policy,
        preview,
        interpreter=RecallInterpreter(
            FallbackInterpreter(get_settings().planning_providers), memory, subject
        ),
        execution_sink=captured.append,
        request_validator=lambda facts: memory.approvals.validate_request_facts(subject, facts),
        plan_transform=lambda plan: prepare_plan(
            memory.approvals,
            subject,
            plan,
            onboarding_context,
            request=req,
            settings=get_settings(),
            metadata=continuation_metadata,
        ),
        preview_authorizer=(
            (
                lambda plan, facts: authority.issue(
                    subject, plan, facts, onboarding_correction_id=correction_id
                )
            )
            if isinstance(preview, HttpPreviewClient)
            else None
        ),
    )
    async with request.app.state.observability.operation(subject, "planning.preview"):
        result = await graph.ainvoke({"trace": []})
        if result.get("status") == "awaiting_approval":
            from core.graph.approval_service import digest

            if onboarding_context:
                result["onboarding_p5"] = onboarding_context
            if continuation_metadata:
                result.update(continuation_metadata)
            elif req.procurement and captured:
                from core.procurement.onboarding import attach

                result, captured[0] = await attach(
                    memory.approvals,
                    get_settings(),
                    subject,
                    req,
                    onboarding_context,
                    result,
                    captured[0],
                )
            result["confirmation_digest"] = digest(result["plan"])
            if captured and memory.approvals.cipher is not None:
                from core.graph.stages import issue_confirmation

                result["auto_confirmation"] = issue_confirmation(
                    memory.approvals, req, subject, captured[0], result
                )
        return result
