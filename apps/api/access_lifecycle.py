"""Authenticated shared lifecycle module used by personnel Sagas."""

from typing import Annotated
from uuid import NAMESPACE_URL, uuid5

from core.access_lifecycle.contracts import CaseWrite, LifecycleRequest
from core.access_lifecycle.report import report
from core.access_lifecycle.service import prepare, register
from core.assets.contracts import InventoryRequest
from fastapi import APIRouter, Header, HTTPException, Request

from apps.api.approvals import ApprovalDep
from apps.api.assets import InventoryDep, checked
from apps.api.auth import SubjectDep

router = APIRouter(prefix="/v1/access-lifecycle", tags=["access-lifecycle"])


@router.post("/cases")
async def create_case(body: CaseWrite, subject: SubjectDep, service: ApprovalDep):
    return await checked(register(service, subject, body))


@router.post("/dry-run")
async def dry_run(
    body: LifecycleRequest, subject: SubjectDep, service: ApprovalDep, inventory: InventoryDep
):
    return await checked(prepare(service, inventory, subject, body, preview=True))


@router.post("/requests")
async def submit(
    body: LifecycleRequest,
    subject: SubjectDep,
    service: ApprovalDep,
    inventory: InventoryDep,
    key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=100)],
):
    if not body.auto_execute:
        raise HTTPException(409, "lifecycle_confirmation_required")
    return await checked(
        service.create(
            body,
            subject,
            str(uuid5(NAMESPACE_URL, "lifecycle:" + key)),
            lambda: prepare(service, inventory, subject, body),
        )
    )


@router.get("/requests/{request_id}")
async def status(request_id: str, subject: SubjectDep, service: ApprovalDep):
    return await checked(report(service, subject, request_id))


@router.post("/requests/{request_id}/replan")
async def replan(
    request_id: str,
    request: Request,
    subject: SubjectDep,
    service: ApprovalDep,
    inventory: InventoryDep,
):
    async with service.connection() as conn:
        row = await service.row(conn, request_id, subject)
        await service.readable(row, subject, conn=conn)
        doc = row["snapshot"].get("lifecycle")
        if doc and doc.get("personnel"):
            raise HTTPException(409, "personnel_replan_entry_required")
        if (
            not doc
            or doc.get("undo_request_id")
            or row["status"] not in {"blocked", "expired", "cancelled"}
        ):
            raise HTTPException(409, "lifecycle_replan_requires_stopped_source")
    snapshot = await checked(
        inventory.create(
            subject, InventoryRequest(person_id=doc["subject_id"]), request.headers["authorization"]
        )
    )
    observed = {s + "/" + r.id for s, inv in snapshot.systems.items() for r in inv.items}
    body = LifecycleRequest.model_validate(
        {
            **{
                k: doc[k]
                for k in (
                    "schema_version",
                    "case_id",
                    "version",
                    "mode",
                    "subject_id",
                    "scope",
                    "effective_at",
                    "source_request",
                    "receipts",
                )
            },
            "snapshot_id": snapshot.id,
            "supersedes": request_id,
            "recipient_mapping": [
                r
                for r in doc["recipient_mapping"]
                if r["system"] + "/" + r["resource_id"] in observed
            ],
        }
    )
    return {
        "request": body.model_dump(mode="json"),
        "preview": await checked(prepare(service, inventory, subject, body, preview=True)),
    }
