"""Small authenticated inventory surface; no client-supplied scope or Plan."""

from typing import Annotated
from uuid import NAMESPACE_URL, UUID, uuid5

from core.assets.contracts import (
    AccountWrite,
    CoverageWrite,
    InventoryRequest,
    InventorySnapshot,
    MappingWrite,
    MetadataWrite,
)
from core.assets.operations import AssetWorkflowRequest
from core.assets.registry import AssetRegistry
from core.assets.service import InventoryService
from core.assets.workflow import prepare_asset, preview_asset
from core.tools.grant import GrantError
from fastapi import APIRouter, Depends, Header, HTTPException, Request

from apps.api.approvals import ApprovalDep
from apps.api.auth import SubjectDep
from apps.api.settings import Settings, get_settings

router = APIRouter(prefix="/v1/assets", tags=["assets"])


def get_inventory_service(
    request: Request, approvals: ApprovalDep, settings: Annotated[Settings, Depends(get_settings)]
):
    client = None
    if settings.mockcorp_transport == "mcp_stdio":
        from core.tools.mcp_gateway import McpReadClient

        client = McpReadClient(settings, request.headers["authorization"])
    return InventoryService(
        approvals,
        settings.provider_grant_secret.get_secret_value(),
        settings.mockcorp_url,
        client=client,
    )


InventoryDep = Annotated[InventoryService, Depends(get_inventory_service)]


@router.post("/operations/preview")
async def operation_preview(
    body: AssetWorkflowRequest, subject: SubjectDep, service: ApprovalDep, inventory: InventoryDep
):
    return await checked(preview_asset(service, inventory, subject, body))


@router.post("/operations")
async def operation_submit(
    body: AssetWorkflowRequest,
    subject: SubjectDep,
    service: ApprovalDep,
    inventory: InventoryDep,
    key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=100)],
):
    if not body.auto_execute:
        raise HTTPException(409, "asset_auto_confirmation_required")
    return await checked(
        service.create(
            body,
            subject,
            str(uuid5(NAMESPACE_URL, "asset:" + key)),
            lambda: prepare_asset(service, inventory, subject, body),
        )
    )


@router.get("/operations/{request_id}/effects")
async def operation_effects(request_id: str, subject: SubjectDep, service: ApprovalDep):
    from core.assets.scope import checked_scope

    async with service.connection() as conn:
        row = await service.row(conn, request_id, subject)
        await service.readable(row, subject, conn=conn)
        if row["snapshot"].get("asset_mode") != "asset_operations_v1":
            raise HTTPException(404, "asset_workflow_not_found")
        scope = await checked(
            checked_scope(
                conn, service.policy, subject, row["snapshot"]["facts"]["target_person_id"]
            )
        )
        effects = await (
            await conn.execute(
                "SELECT receipt_key,operation,resource_id,system,changes,after_version,created_at "
                "FROM mockcorp_asset_effects WHERE tenant=%s AND request_id=%s "
                "ORDER BY created_at,receipt_key",
                (subject.tenant, request_id),
            )
        ).fetchall()
        if any(
            not scope.systems[e["system"]].allowed
            or (e["system"] == "money" and not scope.financial_feedback)
            for e in effects
        ):
            raise HTTPException(403, "asset_effect_read_forbidden")
        return {"items": effects}


async def checked(operation):
    try:
        return await operation
    except GrantError as exc:
        raise HTTPException(exc.status, exc.detail) from exc


@router.get("/subjects")
async def subjects(subject: SubjectDep, service: InventoryDep):
    return await checked(service.targets(subject))


@router.put("/accounts")
async def account(body: AccountWrite, subject: SubjectDep, service: ApprovalDep):
    return await checked(AssetRegistry(service).put(subject, body))


@router.put("/mappings")
async def mapping(body: MappingWrite, subject: SubjectDep, service: ApprovalDep):
    return await checked(AssetRegistry(service).put(subject, body))


@router.put("/metadata")
async def metadata(body: MetadataWrite, subject: SubjectDep, service: ApprovalDep):
    return await checked(AssetRegistry(service).put(subject, body))


@router.put("/coverage")
async def coverage(body: CoverageWrite, subject: SubjectDep, service: ApprovalDep):
    return await checked(AssetRegistry(service).put(subject, body))


@router.post("/inventories", response_model=InventorySnapshot)
async def inventory(
    body: InventoryRequest, subject: SubjectDep, service: InventoryDep, request: Request
):
    return await checked(service.create(subject, body, request.headers["authorization"]))


@router.get("/inventories/{snapshot_id}", response_model=InventorySnapshot)
async def snapshot(snapshot_id: UUID, subject: SubjectDep, service: InventoryDep):
    return await checked(service.get(subject, str(snapshot_id)))


@router.get("/subjects/{person_id}/latest", response_model=InventorySnapshot | None)
async def latest(person_id: str, subject: SubjectDep, service: InventoryDep):
    return await checked(service.latest(subject, person_id))
