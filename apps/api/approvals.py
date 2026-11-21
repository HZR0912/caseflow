"""Authenticated approval API and same-origin Vue console."""

import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated
from uuid import NAMESPACE_URL, UUID, uuid5

from core.graph.approval import ApprovalDecision
from core.graph.approval_service import ApprovalError, ApprovalService
from core.graph.contracts import StrictModel
from core.graph.corrections import ReturnForCorrection
from core.graph.onboarding import PlanningRequest
from core.graph.providers import FallbackInterpreter
from core.graph.workflow import HttpPreviewClient, build_planning_graph
from core.memory.recall import RecallInterpreter
from core.memory.service import MemoryService
from core.tools.payload import PreparedApproval
from core.tools.preview_auth import PreviewAuthority
from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import FileResponse
from pydantic import Field

from apps.api.auth import SubjectDep
from apps.api.settings import get_settings

router = APIRouter()
WEB_DIST = Path(__file__).resolve().parents[1] / "web" / "dist"


def get_approval_service(request: Request):
    return request.app.state.approvals


ApprovalDep = Annotated[ApprovalService, Depends(get_approval_service)]


@router.get("/traces", include_in_schema=False)
@router.get("/eval", include_in_schema=False)
@router.get("/approvals", include_in_schema=False)
async def console():
    if not (WEB_DIST / "index.html").is_file():
        raise ApprovalError(503, "approval_ui_not_built_run_npm_ci_and_build_in_apps_web")
    return FileResponse(WEB_DIST / "index.html", headers={"Cache-Control": "no-store"})


@router.get("/v1/approval-requests/identity", tags=["approvals"])
async def identity(subject: SubjectDep, service: ApprovalDep):
    return {
        **subject.model_dump(),
        "can_create": await service.permitted(subject, "approval.create"),
        "can_review": await service.permitted(subject, "approval.decide"),
        "can_execute": await service.permitted(subject, "approval.execute"),
        "can_reconcile": await service.permitted(subject, "approval.reconcile"),
        "can_resolve": await service.permitted(subject, "approval.resolve"),
        "can_authorize_recovery": await service.permitted(subject, "recovery.authorize"),
    }


async def prepare_submission(
    body, subject, service, request, correction_id=None, *, deterministic=False
):
    """Shared authorized P5 compiler/preview; performs no approval submission."""
    from core.graph.onboarding_p5 import resolve_request

    # Creation-key replay must return its committed original before checking
    # whether that original run has since created the selected account.
    # Historical v1/v2 rows remain readable and executable, but creating a
    # new identity request now requires trusted personnel even in manual mode.
    if not body.target_person_ids:
        raise ApprovalError(409, "onboarding_target_person_required")
    from core.graph.onboarding_continuation import prepare_plan

    resolved_body, onboarding_context = await resolve_request(
        service, subject, body, correction_id=correction_id
    )
    if onboarding_context and not body.auto_execute:
        raise ApprovalError(409, "p5_onboarding_requires_confirmed_auto_flow")
    settings = get_settings()
    captured = []
    continuation_metadata = {}
    preview_authority = PreviewAuthority(service, settings.provider_grant_secret.get_secret_value())
    preview_adapter = HttpPreviewClient(settings.mockcorp_url, request.headers["authorization"])
    if settings.mockcorp_transport == "mcp_stdio":
        from core.tools.mcp_gateway import preview_client

        preview_adapter = preview_client(settings, request.headers["authorization"])
    graph = build_planning_graph(
        resolved_body,
        subject,
        service.policy,
        preview_adapter,
        interpreter=RecallInterpreter(
            FallbackInterpreter([] if deterministic else settings.planning_providers),
            MemoryService(service),
            subject,
        ),
        execution_sink=captured.append if service.cipher is not None else None,
        request_validator=lambda facts: service.validate_request_facts(subject, facts),
        plan_transform=lambda plan: prepare_plan(
            service,
            subject,
            plan,
            onboarding_context,
            request=body,
            settings=settings,
            metadata=continuation_metadata,
        ),
        preview_authorizer=lambda plan, facts: preview_authority.issue(
            subject, plan, facts, onboarding_correction_id=correction_id
        ),
    )
    snapshot = await graph.ainvoke({"trace": []})
    if onboarding_context and snapshot.get("status") == "awaiting_approval":
        snapshot = {**snapshot, "onboarding_p5": onboarding_context}
    if continuation_metadata:
        snapshot.update(continuation_metadata)
    elif body.procurement and captured:
        from core.procurement.onboarding import attach

        snapshot, captured[0] = await attach(
            service, settings, subject, body, onboarding_context, snapshot, captured[0]
        )
    return PreparedApproval(snapshot, captured[0]) if captured else snapshot


@router.post("/v1/approval-requests", tags=["approvals"])
async def submit(
    body: PlanningRequest,
    subject: SubjectDep,
    service: ApprovalDep,
    request: Request,
    creation_key: Annotated[UUID, Header(alias="Idempotency-Key")],
    correction_id: Annotated[str | None, Header(alias="Correction-Id")] = None,
):
    await service.require(subject, "approval.create")

    async def prepare():
        return await prepare_submission(body, subject, service, request, correction_id)

    rid = str(uuid5(NAMESPACE_URL, json.dumps([subject.tenant, subject.id, str(creation_key)])))
    async with request.app.state.observability.operation(subject, "approval.submit", rid):
        return await service.create(
            body, subject, str(creation_key), prepare, correction_id=correction_id
        )


@router.get("/v1/approval-requests", tags=["approvals"])
async def listing(subject: SubjectDep, service: ApprovalDep):
    return {"items": await service.list(subject)}


@router.get("/v1/approval-requests/{request_id}", tags=["approvals"])
async def detail(request_id: UUID, subject: SubjectDep, service: ApprovalDep):
    return await service.get(str(request_id), subject)


@router.post("/v1/approval-requests/{request_id}/decision", tags=["approvals"])
async def decide(
    request_id: UUID,
    body: ApprovalDecision,
    subject: SubjectDep,
    service: ApprovalDep,
    request: Request,
):
    async with observe_existing(request, service, subject, request_id, "approval.decide"):
        return await service.decide(str(request_id), body, subject)


@router.post("/v1/approval-requests/{request_id}/recover", tags=["approvals"])
async def recover(request_id: UUID, subject: SubjectDep, service: ApprovalDep, request: Request):
    async with observe_existing(request, service, subject, request_id, "approval.recover"):
        return await service.recover(str(request_id), subject)


@router.post("/v1/approval-requests/{request_id}/return-for-correction", tags=["approvals"])
async def return_for_correction(
    request_id: UUID, body: ReturnForCorrection, subject: SubjectDep, service: ApprovalDep
):
    from core.graph.corrections import return_request

    return await return_request(service, subject, str(request_id), body)


@router.post("/v1/approval-requests/{request_id}/execute", tags=["execution"])
async def execute(request_id: UUID, subject: SubjectDep, service: ApprovalDep, request: Request):
    async with observe_existing(request, service, subject, request_id, "execution.run") as frame:
        result = await request.app.state.background_jobs.execute(
            str(request_id), subject, request.headers["authorization"]
        )
        if frame is not None:
            frame.output = {"status": result["status"]}
            frame.status = "ok" if result["status"] == "succeeded" else "error"
        return result


@router.get("/v1/approval-requests/{request_id}/background", tags=["execution"])
async def background(request_id: UUID, subject: SubjectDep, request: Request):
    return await request.app.state.background_jobs.get(str(request_id), subject)


@router.get("/v1/approval-requests/{request_id}/events", tags=["approvals"])
async def events(
    request_id: UUID,
    subject: SubjectDep,
    service: ApprovalDep,
    after: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
):
    async with service.session() as (conn, _):
        row = await service.row(conn, str(request_id), subject)
        await service.readable(row, subject, conn=conn)
        items = await (
            await conn.execute(
                "SELECT id,request_id,gate_id,step_id,actor,status,created_at,summary FROM "
                "workflow_events "
                "WHERE request_id=%s AND tenant=%s AND id>%s ORDER BY id LIMIT %s",
                (str(request_id), subject.tenant, after, limit + 1),
            )
        ).fetchall()
        return {
            "items": items[:limit],
            "next_cursor": items[min(len(items), limit) - 1]["id"] if items else after,
            "has_more": len(items) > limit,
        }


@router.post("/v1/approval-requests/{request_id}/cancel", tags=["approvals"])
async def cancel(request_id: UUID, subject: SubjectDep, service: ApprovalDep):
    return await cancel_confirmed(request_id, subject, service)


class Cancellation(StrictModel):
    operation_id: UUID
    plan_hash: str = Field(min_length=64, max_length=64)
    reason: str = Field(min_length=1, max_length=500)


@router.post("/v1/approval-requests/{request_id}/cancellation", tags=["approvals"])
async def cancellation(
    request_id: UUID, body: Cancellation, subject: SubjectDep, service: ApprovalDep
):
    if not body.reason.strip():
        raise ApprovalError(422, "cancellation_reason_required")
    return await cancel_confirmed(request_id, subject, service, body)


async def cancel_confirmed(request_id, subject, service, body=None):
    from core.graph import stages
    from core.graph.approval_service import digest

    # No request execution lock: cancellation records intent while a remote call is in flight.
    async with service.session() as (conn, _), conn.transaction():
        row = await service.row(conn, str(request_id), subject)
        await service.readable(row, subject, conn=conn)
        if row.get("workflow_version") != 2:
            raise ApprovalError(409, "stage_workflow_required")
        if row["requester"] != subject.id:
            await service.require(subject, "recovery.authorize", str(request_id))
        else:
            await service.require(subject, "approval.create", str(request_id))
        # Row lock serializes cancellation against decision/stage state commits.
        row = await (
            await conn.execute(
                "SELECT * FROM approval_requests WHERE id=%s FOR UPDATE", (str(request_id),)
            )
        ).fetchone()
        confirmation = digest(body.model_dump(mode="json")) if body else None
        if body:
            if body.plan_hash != row["plan_hash"]:
                raise ApprovalError(409, "cancellation_plan_changed")
            previous = await (
                await conn.execute(
                    "SELECT actor,summary FROM workflow_events WHERE request_id=%s "
                    "AND status='cancelled' ORDER BY id LIMIT 1",
                    (str(request_id),),
                )
            ).fetchone()
            if previous:
                if (
                    previous["actor"] != subject.id
                    or previous["summary"].get("confirmation_hash") != confirmation
                ):
                    raise ApprovalError(409, "cancellation_confirmation_conflict")
                return await stages.view(service, conn, row, subject)
            if row["status"] in stages.TERMINAL:
                raise ApprovalError(409, "cancellation_already_terminal")
        if row["status"] not in stages.TERMINAL:
            await conn.execute(
                "UPDATE approval_requests SET status='cancelled' WHERE id=%s", (str(request_id),)
            )
            await conn.execute(
                "UPDATE approval_gates SET revoked_at=now(),status='blocked' "
                "WHERE request_id=%s AND status!='completed'",
                (str(request_id),),
            )
            await stages.event(
                conn,
                row,
                "cancelled",
                "cancelled",
                actor=subject.id,
                reason="stop_future_steps_preserve_effects",
                business_reason=body.reason if body else None,
                confirmation_hash=confirmation,
            )
            await service.audit.append(
                conn,
                subject.tenant,
                "user:" + subject.id,
                "approval.cancel",
                {"reason": body.reason, "confirmation_hash": confirmation} if body else {},
                request_id=str(request_id),
            )
            # Keep a queued scan to reconcile any in-flight result independently of write consent.
            await stages.queue(conn, row, subject)
            row["status"] = "cancelled"
        return await stages.view(service, conn, row, subject)


@router.get("/v1/audit/chain", tags=["audit"])
async def audit_chain(
    subject: SubjectDep,
    service: ApprovalDep,
    request_id: UUID | None = None,
):
    """链式审计：按申请或按租户读取。非管理角色只返回其可见范围的记录。"""
    from core.audit.chain import AuditChain

    return {
        "items": await AuditChain(service).chain(subject, str(request_id) if request_id else None)
    }


@router.get("/v1/audit/verify", tags=["audit"])
async def audit_verify(subject: SubjectDep, service: ApprovalDep):
    """重新计算整条链，返回第一处断裂（如果存在）。仅管理员与安全管理员可调用。"""
    from core.audit.chain import AuditChain

    AuditChain.require_chain(subject)
    return await AuditChain(service).verify(subject)


@asynccontextmanager
async def observe_existing(request, service, subject, request_id, name):
    async with service.session() as (conn, _):
        row = await service.row(conn, str(request_id), subject)
        await service.readable(row, subject)
    owner = subject.model_copy(update={"id": row["requester"]})
    async with request.app.state.observability.operation(owner, name, str(request_id)) as frame:
        yield frame
