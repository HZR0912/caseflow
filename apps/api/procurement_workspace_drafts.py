"""Procurement workspace bound to a single, privately owned assistant conversation."""

from uuid import UUID

from core.assistant.procurement_workspace import Save, Submit, WorkspaceDraft
from core.errors import ApprovalError
from core.procurement import intake, supplier
from fastapi import APIRouter

from apps.api.assistant import AssistantRoute, ConversationDep, Key
from apps.api.auth import SubjectDep
from apps.api.procurement import SupplierDep, people
from apps.api.procurement import submit as submit_original

router = APIRouter(
    prefix="/v1/assistant/conversations",
    tags=["assistant"],
    route_class=AssistantRoute,
)


@router.get("/{sid}/procurement-workspace")
async def workspace(sid: UUID, subject: SubjectDep, service: ConversationDep):
    return await WorkspaceDraft(service, subject, str(sid)).get()


async def verify_demand(draft, access, subject, approvals):
    directory = await people(subject, approvals)
    allowed = {
        p["id"] for p in directory["items"] if p["department_id"] == directory["department_id"]
    }
    if any(not set(line.assignee_ids) <= allowed for line in draft.lines):
        raise ApprovalError(403, "procurement_assignee_forbidden")
    catalog = await supplier.catalog(access.client, access.base_url, access.bearer)
    if not {line.item_id for line in draft.lines} <= {item.item_id for item in catalog}:
        raise ApprovalError(422, "procurement_item_unknown")


@router.put("/{sid}/procurement-workspace")
async def save(
    sid: UUID,
    body: Save,
    subject: SubjectDep,
    service: ConversationDep,
    access: SupplierDep,
):
    async def check(draft, approvals):
        await verify_demand(draft, access, subject, approvals)

    return await WorkspaceDraft(service, subject, str(sid)).save(body, check)


@router.post("/{sid}/procurement-workspace/quote")
async def quote(
    sid: UUID,
    body: Save,
    subject: SubjectDep,
    service: ConversationDep,
    access: SupplierDep,
):
    async def fetch(draft, approvals):
        await approvals.require(subject, "approval.create")
        await verify_demand(draft, access, subject, approvals)
        line = draft.lines[0]
        current = await supplier.quote(
            access.client,
            access.base_url,
            access.bearer,
            line.item_id,
            line.quantity,
        )
        if current.tenant != subject.tenant:
            raise ApprovalError(403, "procurement_quote_tenant_mismatch")
        if current.available_seats < line.quantity:
            raise ApprovalError(409, "procurement_insufficient_available_seats")
        return current.model_dump(mode="json")

    return await WorkspaceDraft(service, subject, str(sid)).quote(body, fetch)


@router.post("/{sid}/procurement-workspace/submit")
async def submit(
    sid: UUID,
    body: Submit,
    key: Key,
    subject: SubjectDep,
    service: ConversationDep,
    access: SupplierDep,
):
    async def create(approvals, original_key):
        line = body.draft.lines[0]
        request = intake.ProcurementRequest(
            text="软件采购",
            purpose=body.draft.purpose,
            expected_total_cents=body.expected_total_cents,
            exception_reason=body.exception_reason,
            lines=[
                intake.ProcurementLine(
                    item_id=line.item_id,
                    quantity=line.quantity,
                    assignee_ids=line.assignee_ids,
                    quote=body.quote,
                )
            ],
        )
        return await submit_original(request, access, subject, approvals, original_key)

    return await WorkspaceDraft(service, subject, str(sid)).submit(body, str(key), create)


@router.post("/{sid}/procurement-workspace/submit/lookup")
async def lookup(sid: UUID, body: Submit, key: Key, subject: SubjectDep, service: ConversationDep):
    return await WorkspaceDraft(service, subject, str(sid)).lookup(body, str(key))
