"""Owned D2 conversations; original business authorization and execution remain authoritative."""

from typing import Annotated
from uuid import UUID

import httpx
from core.assistant import onboarding_batches
from core.assistant.adapters import Adapters
from core.assistant.contracts import (
    Confirmation,
    ConversationCreate,
    ProcurementIntake,
    Proposal,
    Submission,
    Turn,
)
from core.assistant.followup import ActionInput, ExplainInput, Followup, Kind
from core.assistant.model import ConfiguredModel
from core.assistant.onboarding_batches import BatchCreate
from core.assistant.protocol import RunInput
from core.assistant.queries import ReadTools
from core.assistant.routing import Router, RoutingModel
from core.assistant.runs import Runs
from core.assistant.service import Conversations
from core.errors import ApprovalError
from core.graph.contracts import StrictModel
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import Field, ValidationError

from apps.api.approvals import ApprovalDep
from apps.api.assets import InventoryDep
from apps.api.auth import SubjectDep
from apps.api.procurement import get_settings_dep


async def _authorized_version_state(request: Request, exc: ApprovalError) -> dict | None:
    subject = getattr(request.state, "assistant_subject", None)
    service = getattr(request.state, "assistant_service", None)
    raw_sid = request.path_params.get("sid")
    if subject is None or service is None or raw_sid is None:
        return None
    try:
        sid = str(UUID(str(raw_sid)))
    except ValueError:
        return None
    fallback = getattr(exc, "assistant_version_state", None)
    return await service.current_state(subject, sid, fallback=fallback)


class AssistantRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request):
            try:
                return await handler(request)
            except ApprovalError as exc:
                action = "reload_current_version"
                if exc.status in (401, 403, 404, 410):
                    action = "clear_private_view_and_revalidate_identity"
                elif exc.status == 503:
                    action = "recover_or_retry_with_original_key"
                recovery = {"action": action, "never_replace_idempotency_key": True}
                content = {"detail": exc.detail, "recovery": recovery}
                if exc.status in (409, 503):
                    state = await _authorized_version_state(request, exc)
                    if state is not None:
                        content.update(state)
                        recovery.update(state)
                return JSONResponse(status_code=exc.status, content=content)

        return handle


router = APIRouter(
    prefix="/v1/assistant/conversations", tags=["assistant"], route_class=AssistantRoute
)


def conversations(service: ApprovalDep, subject: SubjectDep, request: Request):
    conv = Conversations(service, Adapters(service, subject, request))
    request.state.assistant_subject = subject
    request.state.assistant_service = conv
    return conv


ConversationDep = Annotated[Conversations, Depends(conversations)]
Key = Annotated[UUID, Header(alias="Idempotency-Key")]


routing_router = APIRouter(prefix="/v1/assistant", tags=["assistant"], route_class=AssistantRoute)


class RoutingInput(StrictModel):
    text: str = Field(min_length=1, max_length=4000)


def routing_model(request: Request):
    return RoutingModel(get_settings_dep(request))


@routing_router.post("/routing")
async def route_input(
    body: RoutingInput,
    key: Key,
    subject: SubjectDep,
    service: ConversationDep,
    request: Request,
    model: Annotated[ConfiguredModel, Depends(routing_model)],
):
    return await Router(service, model, get_settings_dep(request)).route(
        subject, str(key), body.text
    )


@routing_router.post("/procurement-intake")
async def procurement_intake(
    body: ProcurementIntake, subject: SubjectDep, service: ConversationDep, request: Request
):
    from core.assistant.procurement_conversation import RECIPIENT_SCOPE_REPLY
    from core.assistant.procurement_dialogue import (
        apply_procurement_turn,
        has_department_roster_request,
        recipient_scope_blocked,
    )
    from core.assistant.procurement_draft import check_condition
    from core.assistant.procurement_goal import catalog_matches, requirement_ask, requirement_update
    from core.procurement import supplier

    from apps.api.procurement import get_supplier_access, people, procurement_chat_directory

    service.safe(body.model_dump())
    previous = {}
    if body.context:
        candidate = requirement_update(body.context[-1])
        if candidate.get("intent") and (
            requirement_ask(candidate) or candidate["intent"] == "conditional"
        ):
            previous = candidate
        if requirement_update(body.content).get("intent") or body.content.strip() in {
            "好",
            "好的",
            "可以",
            "确认",
        }:
            previous = {}
    state = requirement_update(body.content, previous)
    intent = state.get("intent", "none")
    result = {"intent": intent, "status": "not_handled", "requirement": state, "ask": None}
    if intent == "none":
        return result
    ask = requirement_ask(state)
    try:
        await service.admit(subject, "procurement")
        group_request = intent == "start" and has_department_roster_request(body.content)
        directory = await (procurement_chat_directory if group_request else people)(
            subject, service.approvals
        )
        recipient_texts = (body.content, body.context[-1]) if previous else (body.content,)
        if any(recipient_scope_blocked(text, directory) for text in recipient_texts):
            return {
                **result,
                "status": "forbidden",
                "requirement": {},
                "ask": {"type": "assignees", "question": RECIPIENT_SCOPE_REPLY, "options": []},
            }
        if ask and not group_request:
            return {**result, "status": "clarify", "ask": ask}
        async for access in get_supplier_access(request, get_settings_dep(request), subject):
            items = await supplier.catalog(access.client, access.base_url, access.bearer)
        catalog = [item.model_dump(mode="json") for item in items]
        matches = []
        for text in (body.content, *reversed(body.context)):
            matches = catalog_matches(text, catalog)
            if matches:
                break
        if len(matches) == 1:
            state["item_id"] = matches[0]["item_id"]
        if group_request:
            state = apply_procurement_turn(
                body.content,
                {**previous, **({"item_id": state["item_id"]} if state.get("item_id") else {})},
                catalog=catalog,
                directory=directory,
                subject_id=subject.id,
                started=True,
            )
            result["requirement"] = state
            if ask := requirement_ask(state):
                return {**result, "status": "clarify", "ask": ask}
        if intent == "conditional":
            if len(matches) != 1:
                return {
                    **result,
                    "status": "clarify",
                    "ask": {
                        "type": "item",
                        "question": "要核对哪个商品的可复用许可？",
                        "options": [
                            {"value": item["item_id"], "label": item["name"]}
                            for item in (matches or catalog)
                        ],
                    },
                }
            result["inventory"] = await check_condition(service.approvals, subject, state)
            if result["inventory"]["available"] < result["inventory"]["required"]:
                return {**result, "status": "condition_not_met"}
    except (ApprovalError, HTTPException) as exc:
        status = exc.status if isinstance(exc, ApprovalError) else exc.status_code
        return {**result, "status": "forbidden" if status in (401, 403) else "unavailable"}
    except (httpx.HTTPError, TimeoutError):
        return {**result, "status": "unavailable"}
    return {**result, "status": "ready"}


def run_model(request: Request):
    return ConfiguredModel(get_settings_dep(request))


ModelDep = Annotated[ConfiguredModel, Depends(run_model)]


def followup_model(request: Request):
    from core.assistant.followup_model import FollowupModel

    return FollowupModel(get_settings_dep(request))


@router.get("/{sid}/followup/{kind}/{rid}")
async def followup_read(
    sid: UUID,
    kind: Kind,
    rid: UUID,
    subject: SubjectDep,
    service: ConversationDep,
    cursor: str | None = Query(None, max_length=16000),
    limit: int = Query(100, ge=1, le=100),
):
    return await Followup(service).read(subject, str(sid), kind, str(rid), cursor, limit)


@router.post("/{sid}/followup/{kind}/{rid}/actions/{action}")
async def followup_action(
    sid: UUID,
    kind: Kind,
    rid: UUID,
    action: str,
    body: ActionInput,
    subject: SubjectDep,
    service: ConversationDep,
):
    return await Followup(service).action(subject, str(sid), kind, str(rid), action, body.token)


@router.post("/{sid}/followup/{kind}/{rid}/explanations")
async def followup_explain(
    sid: UUID,
    kind: Kind,
    rid: UUID,
    body: ExplainInput,
    key: Key,
    subject: SubjectDep,
    service: ConversationDep,
    request: Request,
    model: Annotated[ConfiguredModel, Depends(followup_model)],
):
    from core.assistant.followup_model import Explanations

    return await Explanations(service, model, get_settings_dep(request)).explain(
        subject, str(sid), kind, str(rid), str(key), body.fact_version
    )


def runs(
    service: ConversationDep,
    model: ModelDep,
    request: Request,
    subject: SubjectDep,
    sid: UUID,
    inventory: InventoryDep,
):
    settings = get_settings_dep(request)
    return Runs(
        service,
        model,
        ReadTools(service, subject, str(sid), request, settings, inventory),
        settings,
    )


RunDep = Annotated[Runs, Depends(runs)]


@router.post("/{sid}/runs")
async def run(sid: UUID, body: RunInput, subject: SubjectDep, service: RunDep):
    return await service.start(subject, str(sid), body)


@router.get("/{sid}/runs/{turn_key}")
async def run_result(sid: UUID, turn_key: UUID, subject: SubjectDep, service: RunDep):
    return await service.get(subject, str(sid), str(turn_key))


@router.get("/{sid}/personnel-draft/{turn_key}")
async def personnel_draft(sid: UUID, turn_key: UUID, subject: SubjectDep, service: RunDep):
    result = await service.get(subject, str(sid), str(turn_key))
    draft = ((result.get("result") or {}).get("decision") or {}).get("personnel_draft")
    if result["status"] != "completed" or not draft:
        raise ApprovalError(409, "assistant_personnel_verified_candidate_required")
    return draft


@router.post("")
async def create(
    body: ConversationCreate,
    key: Key,
    subject: SubjectDep,
    service: ConversationDep,
    request: Request,
):
    async def check_intake(conn):
        bound = Conversations(service.approvals.on_connection(conn), service.adapters)
        result = await procurement_intake(body.procurement_intake, subject, bound, request)
        if result["status"] != "ready":
            status = {"forbidden": 403, "unavailable": 503}.get(result["status"], 409)
            raise ApprovalError(status, f"assistant_procurement_{result['status']}")

    if body.business_type == "procurement" and body.procurement_intake is not None:
        return await service.create(
            subject, body.business_type, str(key), check_intake=check_intake
        )
    return await service.create(subject, body.business_type, str(key))


@router.get("")
async def listing(
    subject: SubjectDep,
    service: ConversationDep,
    model: ModelDep,
    after: UUID | None = None,
    limit: int = Query(30, ge=1, le=100),
):
    result = await service.listing(subject, str(after) if after else None, limit)
    # Availability only, so the page can say up front that no model is configured.
    # No provider, model name, endpoint or key is exposed here.
    reason = model.readiness()
    return {**result, "assistant_model": {"available": reason is None, "reason": reason}}


@router.get("/{sid}")
async def get(sid: UUID, subject: SubjectDep, service: ConversationDep):
    return await service.get(subject, str(sid))


@router.get("/{sid}/unfinished")
async def unfinished_requests(sid: UUID, subject: SubjectDep, service: ConversationDep):
    from core.assistant.unfinished import unfinished

    return {"items": await unfinished(service, subject, str(sid))}


@router.get("/{sid}/procurement-options")
async def procurement_options(
    sid: UUID, subject: SubjectDep, service: ConversationDep, request: Request
):
    """Explicit structured fallback reads; no model claim or business write."""
    from core.assistant.procurement_draft import plan
    from core.procurement import supplier

    from apps.api.procurement import available_licenses, get_supplier_access, people

    view = await service.get(subject, str(sid))
    if view["business_type"] != "procurement":
        raise ApprovalError(409, "assistant_business_mismatch")
    people_view = await people(subject, service.approvals)
    licenses = await available_licenses(subject, service.approvals)
    async for access in get_supplier_access(request, get_settings_dep(request), subject):
        catalog = await supplier.catalog(access.client, access.base_url, access.bearer)
    await service.get(subject, str(sid))
    requests = [
        r
        for r in await service.approvals.list(subject)
        if r.get("requester") == subject.id and r.get("summary", {}).get("currency") == "CNY"
    ]
    state = view.get("requirement_state", {})
    stock_plan = None
    if (
        state.get("reuse")
        and state.get("item_id")
        and state.get("quantity")
        and not state.get("ask")
    ):
        try:
            _, _, _, stock_plan = await plan(service.approvals, subject, state, read_only=True)
        except ApprovalError as exc:
            if exc.status not in (409, 503):
                raise
            stock_plan = {"status": "inventory_unavailable", "lines": []}
    return {
        "self_id": subject.id,
        "people": people_view["items"],
        "department_id": people_view["department_id"],
        "catalog": [item.model_dump(mode="json") for item in catalog],
        "requests": [{"id": r["id"], "status": r["status"]} for r in requests],
        "licenses": licenses["items"],
        "requirement_state": state,
        "stock_plan": stock_plan,
        "mode": "structured",
        "effect": "read_only",
        "onboarding_batch": await onboarding_batches.get(service, subject, str(sid)),
    }


@router.post("/{sid}/turns")
async def turn(sid: UUID, body: Turn, subject: SubjectDep, service: ConversationDep):
    return await service.turn(subject, str(sid), body)


class ProcurementPrepare(StrictModel):
    expected_version: int = Field(ge=0)
    quote: bool = True


@router.post("/{sid}/procurement-prepare")
async def procurement_prepare(
    sid: UUID,
    body: ProcurementPrepare,
    subject: SubjectDep,
    service: ConversationDep,
    request: Request,
):
    from core.assistant.procurement_draft import plan, previous_plan, quote_draft

    from apps.api.procurement import get_supplier_access

    sid = str(sid)
    view = await service.get(subject, sid)
    if view["business_type"] != "procurement" or view["submissions"]:
        raise ApprovalError(409, "assistant_procurement_first_request_required")
    try:
        async with (
            service.approvals.session("assistant:" + sid, wait_for_lock=True) as (conn, _),
            conn.transaction(),
        ):
            row = await service.row(conn, subject, sid, lock=True)
            service.version(row, body.expected_version)
            service.version(row, view["version"])
            bound = service.approvals.on_connection(conn)
            state = view.get("requirement_state", {})
            if body.quote:
                async for access in get_supplier_access(
                    request, get_settings_dep(request), subject
                ):
                    result = await quote_draft(bound, subject, state, access)
            else:
                _, _, _, result = await plan(bound, subject, state)
            if view["proposals"]:
                previous = await service.proposal_row(conn, sid, view["proposals"][-1]["revision"])
                result["previous"] = previous_plan(service.open(subject, sid, previous["payload"]))
            return result
    except (httpx.HTTPError, TimeoutError) as exc:
        raise ApprovalError(503, "assistant_procurement_preparation_unavailable") from exc


@router.get("/{sid}/onboarding-options")
async def onboarding_options(sid: UUID, subject: SubjectDep, service: ConversationDep):
    from core.assistant.onboarding_options import options

    return await options(service, subject, str(sid))


@router.post("/{sid}/onboarding-batch")
async def create_onboarding_batch(
    sid: UUID,
    body: BatchCreate,
    key: Key,
    subject: SubjectDep,
    service: ConversationDep,
    request: Request,
):
    from core.assistant import onboarding_batches
    from core.procurement import supplier

    from apps.api.procurement import get_supplier_access

    catalog = set()
    if body.item_ids:
        # Authorize the owned conversation before any provider lookup.
        await service.get(subject, str(sid))
        async for access in get_supplier_access(request, get_settings_dep(request), subject):
            catalog = {
                item.item_id
                for item in await supplier.catalog(access.client, access.base_url, access.bearer)
            }
    return await onboarding_batches.create(service, subject, str(sid), str(key), body, catalog)


@router.get("/{sid}/onboarding-batch")
async def get_onboarding_batch(sid: UUID, subject: SubjectDep, service: ConversationDep):
    from core.assistant.onboarding_batches import get

    return await get(service, subject, str(sid))


@router.post("/{sid}/proposals")
async def propose(sid: UUID, body: Proposal, subject: SubjectDep, service: ConversationDep):
    try:
        return await service.propose(subject, str(sid), body)
    except ValidationError as exc:
        # Do not echo sensitive input in validation diagnostics.
        raise HTTPException(
            422, [{"loc": e["loc"], "type": e["type"]} for e in exc.errors()]
        ) from exc


@router.get("/{sid}/proposals/{revision}")
async def proposal(sid: UUID, revision: int, subject: SubjectDep, service: ConversationDep):
    return await service.proposal(subject, str(sid), revision)


@router.post("/{sid}/confirmations")
async def confirm(sid: UUID, body: Confirmation, subject: SubjectDep, service: ConversationDep):
    return await service.confirm(subject, str(sid), body)


@router.post("/{sid}/submissions")
async def submit(
    sid: UUID, body: Submission, key: Key, subject: SubjectDep, service: ConversationDep
):
    return await service.submit(subject, str(sid), str(body.confirmation_id), str(key))


@router.get("/{sid}/submissions/{key}")
async def recover(sid: UUID, key: UUID, subject: SubjectDep, service: ConversationDep):
    return await service.recover(subject, str(sid), str(key))


@router.get("/{sid}/events")
async def events(
    sid: UUID,
    subject: SubjectDep,
    service: ConversationDep,
    after: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=100),
):
    return await service.events(subject, str(sid), after, limit)


@router.delete("/{sid}")
async def forget(sid: UUID, subject: SubjectDep, service: ConversationDep):
    return await service.forget(subject, str(sid))
