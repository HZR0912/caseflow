"""Employee/HR entry points; all execution uses the shared lifecycle service."""

from typing import Annotated, Literal

from core.access_lifecycle import expiry, personnel
from core.access_lifecycle.personnel_contracts import (
    Acceptance,
    ExpiryAuthorization,
    GrantRenewal,
    HandoverReview,
    HRConfirmation,
    PersonnelCancel,
    PersonnelIntake,
    RecipientAssignment,
    RoleDepartmentReview,
)
from core.graph.corrections import ReturnForCorrection
from fastapi import APIRouter, Header, Query, Request

from apps.api.approvals import ApprovalDep
from apps.api.assets import InventoryDep, checked
from apps.api.auth import SubjectDep

router = APIRouter(prefix="/v1/personnel", tags=["personnel"])


@router.post("/requests/{request_id}/cancel")
async def cancel_intake(
    request_id: str, body: PersonnelCancel, subject: SubjectDep, service: ApprovalDep
):
    from core.errors import ApprovalError

    async with service.session("personnel:" + request_id) as (conn, _), conn.transaction():
        row = await personnel.load(conn, subject, request_id, for_update=True)
        await personnel.readable(conn, service, subject, row)
        member = await personnel.target(conn, subject, row["person_id"])
        await personnel.permit(conn, service, subject, member, "personnel.request")
        if row["requester"] != subject.id:
            raise ApprovalError(403, "personnel_cancel_requester_required")
        if not body.reason.strip():
            raise ApprovalError(422, "cancel_reason_required")
        if row["status"] == "cancelled" and (
            row["version"] != body.expected_version or row["reason"] != body.reason
        ):
            raise ApprovalError(409, "personnel_cancel_confirmation_conflict")
        if row["status"] != "cancelled":
            personnel.expected(row, body.expected_version)
            await conn.execute(
                "UPDATE personnel_requests SET status='cancelled',reason=%s,updated_at=now() "
                "WHERE id=%s",
                (body.reason, request_id),
            )
            await personnel.event(
                conn, row, "cancelled", "cancelled", subject.id, reason=body.reason
            )
            await service.audit.append(
                conn,
                subject.tenant,
                "user:" + subject.id,
                "personnel.cancelled",
                {"personnel_id": request_id, "reason": body.reason},
            )
    return await personnel.get(service, subject, request_id)


@router.post("/requests/{request_id}/replan")
async def replan(
    request_id: str, body: RoleDepartmentReview, subject: SubjectDep, service: ApprovalDep
):
    return await checked(personnel.replan(service, subject, request_id, body.expected_version))


@router.post("/requests/{request_id}/recovery")
async def recover(
    request_id: str,
    body: RoleDepartmentReview,
    request: Request,
    subject: SubjectDep,
    service: ApprovalDep,
    inventory: InventoryDep,
):
    from core.access_lifecycle.role_recovery import request as request_recovery

    return await checked(
        request_recovery(
            service,
            inventory,
            subject,
            request_id,
            body.expected_version,
            request.headers["authorization"],
            request.app.state.background_jobs,
        )
    )


@router.post("/requests")
async def submit(
    body: PersonnelIntake,
    subject: SubjectDep,
    service: ApprovalDep,
    key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=100)],
    correction_id: Annotated[str | None, Header(alias="Correction-Id")] = None,
    confirmation: Annotated[str | None, Header(alias="Personnel-Confirmation")] = None,
):
    return await checked(
        personnel.create(
            service, subject, body, key, correction_id=correction_id, confirmation=confirmation
        )
    )


@router.post("/preview")
async def preview(body: PersonnelIntake, subject: SubjectDep, service: ApprovalDep):
    from core.access_lifecycle.intake_preview import preview as prepare

    return await checked(prepare(service, subject, body))


@router.post("/requests/{request_id}/return-for-correction")
async def return_for_correction(
    request_id: str, body: ReturnForCorrection, subject: SubjectDep, service: ApprovalDep
):
    from core.graph.corrections import return_request

    return await checked(return_request(service, subject, request_id, body, kind="personnel"))


@router.get("/requests")
async def listing(subject: SubjectDep, service: ApprovalDep):
    return await checked(personnel.list_requests(service, subject))


@router.get("/requests/{request_id}")
async def detail(
    request_id: str, subject: SubjectDep, service: ApprovalDep, after: int = Query(default=0, ge=0)
):
    return await checked(personnel.get(service, subject, request_id, after=after))


@router.post("/requests/{request_id}/hr-confirmation")
async def confirm(request_id: str, body: HRConfirmation, subject: SubjectDep, service: ApprovalDep):
    return await checked(personnel.confirm(service, subject, request_id, body))


@router.put("/requests/{request_id}/recipients")
async def recipients(
    request_id: str, body: RecipientAssignment, subject: SubjectDep, service: ApprovalDep
):
    return await checked(personnel.assign(service, subject, request_id, body))


@router.post("/requests/{request_id}/acceptance")
async def acceptance(request_id: str, body: Acceptance, subject: SubjectDep, service: ApprovalDep):
    return await checked(personnel.accept(service, subject, request_id, body))


@router.get("/temporary-grants")
async def grants(subject: SubjectDep, service: ApprovalDep):
    return await checked(expiry.list_grants(service, subject))


@router.post("/requests/{request_id}/handover-review")
async def handover_review(
    request_id: str,
    body: HandoverReview,
    subject: SubjectDep,
    service: ApprovalDep,
):
    return await checked(personnel.review(service, subject, request_id, body))


@router.post("/requests/{request_id}/department-review/{side}")
async def department_review(
    request_id: str,
    side: Literal["source", "destination"],
    body: RoleDepartmentReview,
    subject: SubjectDep,
    service: ApprovalDep,
):
    return await checked(personnel.role_department_review(service, subject, request_id, side, body))


@router.post("/temporary-grants/{grant_id}/expiry-authorization")
async def authorize_expiry(
    grant_id: int, body: ExpiryAuthorization, subject: SubjectDep, service: ApprovalDep
):
    return await checked(expiry.authorize(service, subject, grant_id, body.expected_version))


@router.post("/temporary-grants/{grant_id}/renewal")
async def renew(grant_id: int, body: GrantRenewal, subject: SubjectDep, service: ApprovalDep):
    return await checked(expiry.renew(service, subject, grant_id, body))
