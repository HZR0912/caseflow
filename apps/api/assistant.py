"""Owned D2 conversations; original business authorization and execution remain authoritative."""

import re
from contextlib import aclosing
from typing import Annotated
from uuid import UUID, uuid4

import httpx
from core.assistant import draft_history, model_trace, onboarding_batches, successor_discard
from core.assistant.adapters import Adapters
from core.assistant.aftercare_classifier import AftercareClassifier
from core.assistant.contracts import (
    Confirmation,
    ConversationCreate,
    ProcurementIntake,
    ProcurementRestore,
    Proposal,
    Submission,
    ThinkingMode,
)
from core.assistant.followup import ActionInput, ExplainInput, Followup, Kind
from core.assistant.model import ConfiguredModel, bind_thinking_mode, thinking_parameter
from core.assistant.onboarding_batches import BatchCreate
from core.assistant.procurement_line_edit import EditTurn
from core.assistant.protocol import RunInput
from core.assistant.queries import ReadTools
from core.assistant.routing import Router, RoutingModel
from core.assistant.runs import Runs
from core.assistant.service import Conversations
from core.errors import ApprovalError
from core.graph.contracts import StrictModel
from core.procurement import seat_aftercare, seat_refund_workflow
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

        async def invoke(request):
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
                if allocation_url := getattr(exc, "assistant_allocation_check_url", None):
                    content.update(outcome_unknown=True, allocation_check_url=allocation_url)
                    recovery.update(allocation_check_url=allocation_url)
                if ref := getattr(exc, "assistant_request_ref", None):
                    content["request_ref"] = recovery["request_ref"] = ref
                if exc.status in (409, 503):
                    state = await _authorized_version_state(request, exc)
                    if state is not None:
                        content.update(state)
                        recovery.update(state)
                return JSONResponse(status_code=exc.status, content=content)

        async def handle(request):
            observer = model_trace.registered_observer()
            if observer is None:
                return await invoke(request)
            name = "X-Caseflow-Trace-Id"
            supplied = request.headers.get(name, "")
            trace_id = supplied if re.fullmatch(r"[A-Za-z0-9_-]{1,80}", supplied) else uuid4().hex
            with model_trace.observe(observer, parent_trace=trace_id):
                response = await invoke(request)
            response.headers[name] = trace_id
            return response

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
    thinking_mode: ThinkingMode | None = Field(default=None, exclude_if=lambda v: v != "deep")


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
    model = bind_thinking_mode(model, body.thinking_mode)
    return await Router(service, model, get_settings_dep(request)).route(
        subject, str(key), body.text
    )


def interpreter_model(request: Request):
    from core.assistant.procurement_interpreter import ProcurementInterpreterModel

    return ProcurementInterpreterModel(
        get_settings_dep(request), client=getattr(request.app.state, "assistant_model_client", None)
    )


InterpreterDep = Annotated[ConfiguredModel, Depends(interpreter_model)]


def aftercare_classifier_model(request: Request):
    return AftercareClassifier(
        get_settings_dep(request), client=getattr(request.app.state, "assistant_model_client", None)
    )


AftercareClassifierDep = Annotated[AftercareClassifier, Depends(aftercare_classifier_model)]

_OTHER_BUSINESS_LABELS = {
    "onboarding": "员工入职",
    "offboarding": "员工离职",
    "role_change": "转岗与权限变更",
}


async def _fetch_catalog(request: Request, subject: SubjectDep) -> list[dict]:
    from core.procurement import supplier

    from apps.api.procurement import get_supplier_access

    async with aclosing(
        get_supplier_access(request, get_settings_dep(request), subject)
    ) as accesses:
        access = await anext(accesses)
        items = await supplier.catalog(access.client, access.base_url, access.bearer)
    return [item.model_dump(mode="json") for item in items]


def _missing_intake_ask(state: dict, catalog: list[dict]) -> dict | None:
    item_id = state.get("item_id") or (
        state["lines"][0].get("item_id") if state.get("lines") else None
    )
    quantity = state.get("quantity") or (
        state["lines"][0].get("quantity") if state.get("lines") else None
    )
    assignees = state.get("assignee_ids") or (
        state["lines"][0].get("assignee_ids") if state.get("lines") else []
    )
    if not item_id:
        missing_qty = "和席位数量" if not quantity else ""
        ask_qty = "、需要几席" if not quantity else ""
        return {
            "type": "item",
            "question": f"还差采购商品{missing_qty}，请告诉我要采购哪款商品{ask_qty}？",
            "options": [{"value": item["item_id"], "label": item["name"]} for item in catalog],
        }
    if not quantity:
        return {
            "type": "quantity",
            "question": f"已记下 {item_id}，还差席位数量，请问需要几席？",
            "options": [{"value": n, "label": f"{n} 席"} for n in range(1, 6)],
        }
    if not assignees and not state.get("deferred_assignment"):
        return {
            "type": "assignees",
            "question": f"已记下 {item_id} {quantity} 席，还差使用人名单，请问给谁用？",
            "options": [],
        }
    if not state.get("purpose"):
        return {
            "type": "purpose",
            "question": "还差采购用途，请问这次采购用于什么场景？",
            "options": [],
        }
    return None


def _intake_requirement_ask(state: dict) -> dict | None:
    from core.assistant.procurement_goal import requirement_ask

    if ask := requirement_ask(state):
        return ask
    if state.get("pending_question") == "assignees_unmatched":
        return {
            "type": "assignees",
            "question": "使用人名单尚未明确，请提供完整人员名单。",
            "options": [],
        }
    return None


def _expired_intake() -> dict:
    return {
        "intent": "none",
        "status": "clarify",
        "requirement": {},
        "ask": {
            "type": "restart",
            "question": "采购澄清已失效，请重新说明完整采购需求。",
            "options": [],
        },
    }


async def _admit_procurement_intake(subject, service):
    from core.memory.organization import ensure_active_member

    from apps.api.workspace import PROCUREMENT_POLICY_UNAVAILABLE, procurement_create_decision

    # Same active-member and approval.create checks as Conversations.admit,
    # without probing unrelated workspace actions that can mask this decision.
    async with service.approvals.connection() as conn:
        if not await ensure_active_member(conn, subject):
            raise ApprovalError(403, "assistant_org_membership_required")
    decision = await procurement_create_decision(subject, service.approvals)
    if decision.degraded:
        raise ApprovalError(503, PROCUREMENT_POLICY_UNAVAILABLE)
    if not decision.allow:
        raise ApprovalError(403, "approval_create_not_authorized")


def _intake_failure(intent, reason, *, forbidden=True, recipient=False):
    from core.assistant.procurement_conversation import RECIPIENT_SCOPE_REPLY

    ask = None
    if forbidden:
        ask = {
            "type": "assignees" if recipient else "permission",
            "question": (
                RECIPIENT_SCOPE_REPLY if recipient else "当前身份无权办理采购，本轮未创建申请。"
            ),
            "options": [],
        }
    return {
        "intent": intent,
        "status": "forbidden" if forbidden else "unavailable",
        "reason": reason,
        "requirement": {},
        "ask": ask,
    }


def _intake_stage_failure(intent, stage, exc):
    from apps.api.workspace import PROCUREMENT_POLICY_UNAVAILABLE

    status = getattr(exc, "status", getattr(exc, "status_code", None))
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
    detail = getattr(exc, "detail", None)
    if detail == PROCUREMENT_POLICY_UNAVAILABLE:
        return _intake_failure(intent, PROCUREMENT_POLICY_UNAVAILABLE, forbidden=False)
    if status in (401, 403):
        reason = f"procurement_{stage}_denied"
        if detail in ("subject_inactive", "assistant_org_membership_required"):
            reason = "procurement_membership_denied"
        return _intake_failure(intent, reason)
    return _intake_failure(intent, f"procurement_{stage}_unavailable", forbidden=False)


async def _deterministic_procurement_intake(
    body: ProcurementIntake,
    subject: SubjectDep,
    service: Conversations,
    request: Request,
    *,
    cached=None,
    previous=None,
) -> dict:
    """Zero-LLM deterministic intake validator (safe inside create lock/tx)."""
    from core.assistant.procurement_conversation import invalid_intake_snapshot
    from core.assistant.procurement_dialogue import (
        apply_procurement_turn,
        has_department_roster_request,
        recipient_scope_blocked,
    )
    from core.assistant.procurement_draft import check_condition
    from core.assistant.procurement_goal import catalog_matches, requirement_update
    from core.assistant.procurement_interpreter import is_affirmative_only

    from apps.api.procurement import people, procurement_chat_directory

    if cached is not None:
        state = dict(cached.requirement)
        intent = state.get("intent") if state.get("intent") in {"start", "conditional"} else "start"
        result = {"intent": intent, "status": "not_handled", "requirement": state, "ask": None}
        stage = "admission"
        try:
            await _admit_procurement_intake(subject, service)
            stage = "directory"
            group_request = intent == "start" and has_department_roster_request(body.content)
            directory = await (procurement_chat_directory if group_request else people)(
                subject, service.approvals
            )
            if any(recipient_scope_blocked(text, directory) for text in cached.texts):
                return _intake_failure(
                    intent, "procurement_recipient_scope_blocked", recipient=True
                )
            stage = "catalog"
            catalog = await _fetch_catalog(request, subject)
            invalid = invalid_intake_snapshot(state, catalog, directory)
            if invalid == "assignees":
                return _intake_failure(
                    intent, "procurement_recipient_snapshot_invalid", recipient=True
                )
            if not cached.ready:
                return {**result, "status": "clarify", "ask": _intake_requirement_ask(state)}
            if invalid == "item":
                return {
                    **result,
                    "status": "clarify",
                    "ask": {
                        "type": "item",
                        "question": "还差采购商品，请告诉我要采购哪款商品？",
                        "options": [
                            {"value": item["item_id"], "label": item["name"]} for item in catalog
                        ],
                    },
                }
            if intent == "conditional":
                if not state.get("item_id"):
                    return {
                        **result,
                        "status": "clarify",
                        "ask": {
                            "type": "item",
                            "question": "要核对哪个商品的可复用许可？",
                            "options": [
                                {"value": item["item_id"], "label": item["name"]}
                                for item in catalog
                            ],
                        },
                    }
                stage = "condition"
                result["inventory"] = await check_condition(service.approvals, subject, state)
                if result["inventory"]["available"] < result["inventory"]["required"]:
                    return {
                        **result,
                        "status": "condition_not_met",
                        "reason": "procurement_condition_not_met",
                    }
        except (ApprovalError, HTTPException, httpx.HTTPError, TimeoutError) as exc:
            return _intake_stage_failure(intent, stage, exc)
        return {**result, "status": "ready"}

    if previous is None:
        previous = {}
        if body.intake_key is not None:
            return _expired_intake()
        if not requirement_update(body.content).get("intent") and not is_affirmative_only(
            body.content
        ):
            for earlier in body.context:
                previous = requirement_update(earlier, previous)
    state = requirement_update(body.content, previous)
    intent = state.get("intent", "none")
    result = {"intent": intent, "status": "not_handled", "requirement": state, "ask": None}
    if intent == "none":
        return result
    ask = _intake_requirement_ask(state)
    stage = "admission"
    try:
        await _admit_procurement_intake(subject, service)
        stage = "directory"
        group_request = intent == "start" and has_department_roster_request(body.content)
        directory = await (procurement_chat_directory if group_request else people)(
            subject, service.approvals
        )
        recipient_texts = (
            (body.content, *body.context) if previous or body.unified else (body.content,)
        )
        if any(recipient_scope_blocked(text, directory) for text in recipient_texts):
            return _intake_failure(intent, "procurement_recipient_scope_blocked", recipient=True)
        stage = "catalog"
        catalog = await _fetch_catalog(request, subject)
        matches = []
        for text in (body.content, *reversed(body.context)):
            matches = catalog_matches(text, catalog)
            if matches:
                break
        if len(matches) == 1:
            state["item_id"] = matches[0]["item_id"]
        elif body.item_id and any(item["item_id"] == body.item_id for item in catalog):
            state["item_id"] = body.item_id
        invalid = None
        if group_request or body.unified or body.intake_key is not None:
            state = apply_procurement_turn(
                body.content,
                {**previous, **({"item_id": state["item_id"]} if state.get("item_id") else {})},
                catalog=catalog,
                directory=directory,
                subject_id=subject.id,
                started=True,
            )
            result["requirement"] = state
            invalid = invalid_intake_snapshot(state, catalog, directory)
            if invalid == "assignees":
                return _intake_failure(
                    intent, "procurement_recipient_snapshot_invalid", recipient=True
                )
            ask = _intake_requirement_ask(state)
        if not state.get("item_id") and not state.get("lines"):
            return {**result, "status": "clarify", "ask": _missing_intake_ask(state, catalog)}
        if ask:
            return {**result, "status": "clarify", "ask": ask}
        if invalid == "item":
            return {**_expired_intake(), "reason": "procurement_item_snapshot_invalid"}
        # Ordinary rules-mode drafts may collect purpose in the conversation.
        if (
            (body.unified and state.get("pending_question") == "purpose")
            or (state.get("deferred_assignment") and not state.get("purpose"))
        ) and (missing := _missing_intake_ask(state, catalog)):
            return {**result, "status": "clarify", "ask": missing}
        if intent == "conditional":
            if not state.get("item_id"):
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
            stage = "condition"
            result["inventory"] = await check_condition(service.approvals, subject, state)
            if result["inventory"]["available"] < result["inventory"]["required"]:
                return {
                    **result,
                    "status": "condition_not_met",
                    "reason": "procurement_condition_not_met",
                }
    except (ApprovalError, HTTPException, httpx.HTTPError, TimeoutError) as exc:
        return _intake_stage_failure(intent, stage, exc)
    return {**result, "status": "ready"}


@routing_router.post("/procurement-intake")
async def procurement_intake(
    body: ProcurementIntake,
    subject: SubjectDep,
    service: ConversationDep,
    request: Request,
    model: InterpreterDep,
):
    from apps.api import procurement_inquiries

    result = await _procurement_intake(body, subject, service, request, model)
    if (
        body.unified
        and result["status"] == "forbidden"
        and result.get("inquiry") is None
        and procurement_inquiries.explicit_amount_approval_inquiry(body.content)
    ):
        inquiry = await procurement_inquiries.blocked_procurement_policy_inquiry(
            request, subject, service.approvals
        )
        return {**result, "inquiry": inquiry}
    return result


def _independent_intake_clauses(text):
    from apps.api.procurement_inquiries import NON_REQUESTED_POLICY, POLICY_QUOTE

    for sentence in re.finditer(
        r"([^。；;！？!?\r\n]+)([。；;！？!?\r\n]|$)", POLICY_QUOTE.sub("…", text)
    ):
        content, boundary = sentence.groups()
        if not NON_REQUESTED_POLICY.search(content):
            clauses = re.split(r"[，,]", content)
            for clause in clauses[:-1]:
                yield clause.strip()
            yield f"{clauses[-1].strip()}{boundary}"


def _bare_intake_purpose(text, catalog):
    """Recognize a short business-use answer to an outstanding purpose question."""
    from core.assistant.procurement_dialogue import is_self_use_only_purpose
    from core.assistant.procurement_goal import MONEY, QUANTITY

    from apps.api.procurement_inquiries import SKU, WRITE_INTENT

    value = text.strip().rstrip("。！!").rstrip()
    if not re.fullmatch(r"[\w ·-]{2,60}", value) or is_self_use_only_purpose(value):
        return None
    if (
        SKU.search(value)
        or any(
            re.search(rf"(?<![\w-]){re.escape(item['item_id'])}(?![\w-])", value, re.I)
            for item in catalog
        )
        or WRITE_INTENT.search(value)
        or QUANTITY.search(value)
        or MONEY.search(value)
        or re.search(
            r"不|别|无|否|未|待定|暂|稍后|以后|占位|什么|多少|[吗么呢]$|"
            r"用途|预算|使用人|名单|席位数|库存|撤回|撤销|取消|停办|删除|删掉|移除|"
            r"改[成到为]|换[成为]|更换|更改|调整|追加|加购|补购|新购|采购",
            value,
        )
    ):
        return None
    if re.search(
        r"开发|验证|测试|维护|运维|集成|构建|编译|排障|部署|迁移|培训|演练|分析|评估|审计|验收|演示|调试",
        value,
    ):
        return value
    return None


def _intake_conflict_response(inquiry):
    return {
        "intent": "none",
        "status": "clarify",
        "requirement": {},
        "ask": None,
        "action": "reply",
        "reply": "本轮采购操作相互冲突，本轮未更改采购需求。请确认要保留哪项操作。",
        **({"inquiry": inquiry} if inquiry is not None else {}),
    }


async def _procurement_intake(body, subject, service, request, model):
    with model_trace.outbound("procurement_intake") as scope:
        trace = {} if scope else None
        result = await _procurement_intake_result(body, subject, service, request, model, trace)
    if scope:
        source = trace.get("source", "rules")
        if source == "model" and (
            (result.get("reason") and result["status"] != "condition_not_met")
            or (result["status"] == "not_handled" and not result.get("action"))
        ):
            source = "discarded"
        branch = result.get("action") or result["status"]
        scope.decision(
            source,
            schema="turn_proposal.v2",
            protocol=trace.get("protocol"),
            selected_branch=branch,
            fallback_reason=trace.get("reason")
            or ("proposal_not_used" if source == "discarded" else None),
        )
    return result


async def _procurement_intake_result(body, subject, service, request, model, trace):
    from core.assistant.procurement_conversation import (
        blocked_proposal,
        interpreter_scoreboard,
        invalid_intake_snapshot,
        plan_proposal,
        prepare_proposal_recipients,
        process_investigation,
        project_proposal,
        proposal_ask,
        proposal_base,
        proposed_edits,
        requests_draft_quote,
        stock_draft_condition,
        unmet_proposal_condition,
    )
    from core.assistant.procurement_dialogue import (
        explicit_purpose,
        recipient_scope_blocked,
        revocation_kind,
    )
    from core.assistant.procurement_goal import catalog_matches, requirement_update
    from core.assistant.procurement_interpreter import (
        INTAKE_CACHE,
        ProcurementInterpreter,
        SetDraftMetaOp,
        TurnProposal,
        UpdateLineOp,
        is_affirmative_only,
        is_short_chitchat,
    )
    from core.assistant.procurement_ops import (
        explicit_line_edit_conflict,
        explicit_single_line_removal,
        ground_line_adds,
        reduce_procurement_draft,
    )

    from apps.api import procurement_inquiries

    model = bind_thinking_mode(model, body.thinking_mode)
    service.safe(body.model_dump(mode="json", exclude={"thinking_mode"}))

    # Deterministic zero-cost pre-guards.
    if is_affirmative_only(body.content):
        if body.unified:
            return {
                "intent": "none",
                "status": "not_handled",
                "requirement": {},
                "ask": None,
                "action": "reply",
                "reply": "请明确要办理的采购需求。单独确认不会开始办理或提交申请。",
            }
        return {"intent": "none", "status": "not_handled", "requirement": {}, "ask": None}
    if body.unified and is_short_chitchat(body.content):
        return {
            "intent": "none",
            "status": "not_handled",
            "requirement": {},
            "ask": None,
            "action": "reply",
            "reply": (
                "你好！我可以帮你查询软件目录参考价、可复用席位与采购制度，"
                "或起草和办理软件采购申请。请直接说明你的需求。"
            ),
        }
    if body.unified and requests_draft_quote(body.content):
        return {
            "intent": "none",
            "status": "not_handled",
            "requirement": {},
            "ask": None,
            "action": "reply",
            "reply": (
                "当前还没有采购草稿，请先说明需要采购的商品和数量，"
                "起草后再申请正式报价。本轮未取报价或提交申请。"
            ),
        }

    parent = (
        INTAKE_CACHE.get(subject.tenant, subject.id, body.intake_key)
        if body.intake_key is not None
        else None
    )
    if body.intake_key is not None and (parent is None or len(parent.texts) >= 9):
        return _expired_intake()
    previous = parent.requirement if parent is not None else {}
    history = parent.texts if parent is not None else tuple(body.context)

    async def conflict_inquiry():
        if not body.unified:
            return None
        for clause in _independent_intake_clauses(body.content):
            if procurement_inquiries.WRITE_INTENT.search(clause):
                continue
            policy_question = procurement_inquiries.explicit_amount_approval_inquiry(clause)
            if policy_question:
                topic, text = "policy", policy_question
            elif re.search(r"[?？]|吗$|呢$|查(?:一下)?|问(?:一下)?|请说明", clause):
                topic, text = procurement_inquiries.inquiry_topic(clause, {}), clause
            else:
                continue
            if topic:
                return await procurement_inquiries.inquiry_result(
                    procurement_inquiries.Inquiry(topic=topic, text=text, item_id=body.item_id),
                    request,
                    subject,
                    service.approvals,
                    allow_explicit_item=body.item_id is not None,
                )
        return None

    def issue(result, interpretation=None):
        if result["status"] not in {"ready", "clarify"}:
            return result
        key = uuid4()
        ready = result["status"] == "ready"
        INTAKE_CACHE.put(
            subject.tenant,
            subject.id,
            key,
            interpretation=interpretation,
            requirement=result["requirement"],
            content=body.content,
            parent_key=body.intake_key,
            chain_id=parent.chain_id if parent else None,
            previous_texts=history,
            ready=ready,
        )
        return {
            **result,
            **({"action": "start_procurement"} if ready else {}),
            "intake_key": str(key),
        }

    revoked = revocation_kind(body.content)
    if body.unified and revoked == "purchase":
        return {
            "intent": "withdrawn",
            "status": "not_handled",
            "requirement": {},
            "ask": None,
            "action": "reply",
            "reply": "采购办理已暂停。本轮未创建或更改采购申请。",
        }

    if stock_draft_condition(body.content):
        # An intake result only admits the conversation. The saved turn must
        # verify fresh evidence through the graph, even with a valid cache key.
        try:
            await _admit_procurement_intake(subject, service)
        except (ApprovalError, HTTPException, httpx.HTTPError, TimeoutError) as exc:
            return _intake_stage_failure("conditional", "admission", exc)
        view = {"requirement_state": previous, "turns": []}
        investigation = await service.investigate_procurement(
            subject, body.content, view, request, model
        )
        async with service.approvals.connection() as conn:
            state, reply, read_only = await process_investigation(
                subject, view, {"content": body.content}, conn, investigation
            )
        if read_only:
            false = any(line["outcome"] == "false" for line in investigation.condition_trace)
            return {
                "intent": "conditional",
                "status": "condition_not_met" if false else "not_handled",
                "requirement": {},
                "ask": None,
                "action": "reply",
                "reply": reply,
            }
        return issue(
            {
                "intent": "conditional",
                "status": "ready",
                "requirement": state,
                "ask": None,
            }
        )

    interpreted = None
    prefetched_catalog: list[dict] | None = None
    catalog_error = None
    if not revoked and model.readiness() is None:
        try:
            prefetched_catalog = await _fetch_catalog(request, subject)
        except (ApprovalError, HTTPException, httpx.HTTPError, TimeoutError) as exc:
            prefetched_catalog = []
            catalog_error = exc
        recent = [{"user": item} for item in history] if history else None
        scoreboard = interpreter_scoreboard({"requirement_state": previous})
        if (
            previous
            and scoreboard.get("last_question") is None
            and prefetched_catalog
            and (pending_ask := proposal_ask(previous, prefetched_catalog))
        ):
            scoreboard["last_question"] = f"{pending_ask['type']}: {pending_ask['question']}"
        interpreter = ProcurementInterpreter(model, service.approvals, get_settings_dep(request))
        interpreted = await interpreter.interpret(
            body.content,
            catalog=prefetched_catalog,
            scoreboard=scoreboard,
            recent_turns=recent,
        )
        if trace is not None:
            trace.update(
                source="model" if interpreted is not None else "fallback",
                protocol="validated" if interpreted is not None else None,
                reason=None if interpreted is not None else interpreter._last_error_kind,
            )
    elif not revoked and trace is not None:
        trace.update(source="fallback", reason=model.readiness())

    if interpreted is not None:
        catalog = prefetched_catalog or []
        interpreted = ground_line_adds(interpreted, body.content, proposal_base(previous), catalog)
        plan = plan_proposal(interpreted, previous, utterance=body.content, catalog=catalog)
        base = {"intent": "none", "status": "not_handled", "requirement": {}, "ask": None}
        directory, assignees = None, {}
        # A policy-only proposal can omit an explicit purchase. Check its scope without
        # translating that omitted purchase into a write or projecting it into the draft.
        omitted_purchase = (
            body.unified
            and not plan.requires_procurement_admit
            and plan.policy_inquiries
            and procurement_inquiries.explicit_amount_approval_inquiry(body.content)
            and any(
                not clause.endswith(("?", "？"))
                and requirement_update(clause).get("intent") in {"start", "conditional"}
                for clause in _independent_intake_clauses(body.content)
            )
        )
        edits = proposed_edits(plan)
        empty_intake_turn = (
            body.unified
            and parent is not None
            and not edits
            and not plan.conflict_clarify
            and not plan.requested_withdraw
            and not plan.requested_quote
            and not plan.routing_ops
            and not plan.inquiries
            and not revoked
            and not procurement_inquiries.inquiry_topic(body.content, previous)
        )
        model_only_clarifies = plan.conversational_ops and all(
            op.op == "clarify_needed" for op in plan.conversational_ops
        )
        # An exact single-line deletion can recover an omitted edit, but must pass
        # the same planner, admission and snapshot checks as a model-proposed edit.
        if empty_intake_turn and model_only_clarifies and not requests_draft_quote(body.content):
            normalized_lines = reduce_procurement_draft(
                proposal_base(previous), [], catalog=catalog
            ).draft.get("lines", [])
            if remove_op := explicit_single_line_removal(
                body.content, normalized_lines, catalog=catalog
            ):
                if trace is not None:
                    trace.update(source="discarded", reason="deterministic_line_removal")
                interpreted = TurnProposal(schema_version=2, ops=[remove_op])
                plan = plan_proposal(interpreted, previous, utterance=body.content, catalog=catalog)
                edits = proposed_edits(plan)
                empty_intake_turn = False

        if (
            empty_intake_turn
            and model_only_clarifies
            and (previous.get("ask") or proposal_ask(previous, catalog) or {}).get("type") == "item"
            and not re.search(r"[?？]|不|别|撤回|取消|删除|删掉", body.content)
            and len(matches := catalog_matches(body.content, catalog)) == 1
        ):
            pending_lines = [
                line
                for line in reduce_procurement_draft(
                    proposal_base(previous), [], catalog=catalog
                ).draft.get("lines", [])
                if not line.get("item_id")
            ]
            if len(pending_lines) == 1:
                interpreted = TurnProposal(
                    schema_version=2,
                    ops=[
                        UpdateLineOp(
                            op="update_line",
                            target_line_id=pending_lines[0]["line_id"],
                            new_item_id=matches[0]["item_id"],
                        )
                    ],
                )
                plan = plan_proposal(interpreted, previous, utterance=body.content, catalog=catalog)
                edits = proposed_edits(plan)
                empty_intake_turn = False

        purpose_reply = None
        if empty_intake_turn and not previous.get("purpose"):
            purpose_reply = explicit_purpose(body.content)
            if (
                not purpose_reply
                and (previous.get("ask") or proposal_ask(previous, catalog) or {}).get("type")
                == "purpose"
                and model_only_clarifies
            ):
                purpose_reply = _bare_intake_purpose(body.content, catalog)
        if plan.requires_procurement_admit or omitted_purchase or purpose_reply:
            stage = "admission"
            try:
                await _admit_procurement_intake(subject, service)
                stage = "directory"
                directory, assignees, plan = await prepare_proposal_recipients(
                    plan,
                    previous,
                    (body.content, *history),
                    subject,
                    service.approvals,
                    utterance=body.content,
                )
                if assignees is None:
                    if invalid_intake_snapshot(previous, [], directory) == "assignees":
                        reason = "procurement_recipient_snapshot_invalid"
                    elif any(
                        recipient_scope_blocked(text, directory)
                        for text in (body.content, *history)
                    ):
                        # Keep explicit out-of-scope and unknown tokens indistinguishable.
                        reason = None
                    else:
                        # The model introduced a recipient the selectable roster cannot verify.
                        reason = "procurement_interpreted_recipient_blocked"
                    blocked = await blocked_proposal(plan, request, subject, service.approvals)
                    return {**blocked.response(), **({"reason": reason} if reason else {})}
                stage = "catalog"
                if catalog_error is not None and (
                    plan.conflict_clarify or proposed_edits(plan) or purpose_reply
                ):
                    raise catalog_error
                if parent and invalid_intake_snapshot(previous, catalog, directory) == "item":
                    return {**_expired_intake(), "reason": "procurement_item_snapshot_invalid"}
            except (ApprovalError, HTTPException, httpx.HTTPError, TimeoutError) as exc:
                failure = _intake_stage_failure("start", stage, exc)
                if (
                    stage == "admission"
                    and getattr(exc, "detail", None) == "approval_create_not_authorized"
                    and plan.recipients_to_check
                ):
                    # Keep the same private denial for a request with an unavailable roster.
                    failure = _intake_failure(
                        "start", "procurement_recipient_scope_blocked", recipient=True
                    )
                    failure.pop("reason")
                if failure["status"] == "forbidden" and plan.policy_inquiries:
                    blocked = await blocked_proposal(plan, request, subject, service.approvals)
                    failure["inquiry"] = blocked.inquiry
                return failure

        edits = proposed_edits(plan)
        if purpose_reply and not edits:
            edits = [SetDraftMetaOp(op="set_draft_meta", purpose=purpose_reply)]
        state, ask, inventory = previous, None, None
        if edits:
            state = project_proposal(previous, edits, catalog, assignees)
            if (
                body.unified
                and not state.get("purpose")
                and not any(
                    isinstance(op, SetDraftMetaOp) and (op.purpose or "").strip() for op in edits
                )
                and (purpose := explicit_purpose(body.content))
            ):
                state["purpose"] = purpose
            ask = state.get("ask") or proposal_ask(state, catalog)
            if ask is None:
                try:
                    # Clarifying parents have never passed the inventory check, so
                    # unchanged hard-condition lines must still be checked on completion.
                    checked_prior = {} if body.unified and parent and not parent.ready else previous
                    inventory = await unmet_proposal_condition(
                        service.approvals, subject, checked_prior, state, directory["department_id"]
                    )
                except (ApprovalError, HTTPException, httpx.HTTPError, TimeoutError) as exc:
                    failure = _intake_stage_failure(state["intent"], "condition", exc)
                    if failure["status"] == "forbidden" and plan.policy_inquiries:
                        blocked = await blocked_proposal(plan, request, subject, service.approvals)
                        failure["inquiry"] = blocked.inquiry
                    return failure

        inquiry = None
        if plan.inquiries:
            op = plan.inquiries[0]
            # Hard conditions already report stock; use the single inquiry slot for
            # the independent policy or price question instead of duplicating stock.
            recover_policy = False
            if (
                edits
                and state.get("hard_condition")
                and any(candidate.topic == "reusable_license" for candidate in plan.inquiries)
            ):
                if plan.policy_inquiries:
                    op = plan.policy_inquiries[0]
                else:
                    op = next(
                        (
                            candidate
                            for candidate in plan.inquiries
                            if candidate.topic == "directory_price"
                        ),
                        op,
                    )
                    recover_policy = (
                        op.topic == "reusable_license"
                        and body.unified
                        and bool(
                            procurement_inquiries.explicit_amount_approval_inquiry(body.content)
                        )
                    )
            if recover_policy:
                inquiry = await procurement_inquiries.blocked_procurement_policy_inquiry(
                    request, subject, service.approvals
                )
            else:
                inquiry = await procurement_inquiries.inquiry_result(
                    procurement_inquiries.Inquiry(
                        topic=op.topic, text=op.question, item_id=op.item_id or body.item_id
                    ),
                    request,
                    subject,
                    service.approvals,
                    allow_explicit_item=bool(op.item_id or body.item_id),
                )
        elif plan.conflict_clarify:
            inquiry = await conflict_inquiry()
        read = {"inquiry": inquiry} if inquiry is not None else {}
        if plan.conflict_clarify:
            return _intake_conflict_response(inquiry)
        if edits:
            result = {**base, **read, "intent": state["intent"], "requirement": state}
            if ask:
                return issue({**result, "status": "clarify", "ask": ask}, interpreted)
            if inventory:
                return {
                    **result,
                    "status": "condition_not_met",
                    "reason": "procurement_condition_not_met",
                    "inventory": inventory,
                }
            return issue({**result, "status": "ready"}, interpreted)
        if inquiry is not None:
            return {**base, **read, "action": "inquiry"}
        if plan.routing_ops:
            biz = plan.routing_ops[0].business
            caps = await service.capabilities(subject)
            can_start = bool((caps.get(biz) or {}).get("can_start"))
            label = _OTHER_BUSINESS_LABELS.get(biz, biz)
            message = (
                f"你的需求属于{label}业务，请切换到对应入口办理，未创建采购会话。"
                if can_start
                else f"你的需求属于{label}业务，当前身份无权发起该业务，未创建采购会话。"
            )
            return {
                **base,
                "action": "route_business",
                "routing": {
                    "kind": "business",
                    "business": biz,
                    "second": None,
                    "target": None,
                    "can_start": can_start,
                    "can_start_second": False,
                    "message": message,
                },
            }
        if plan.ordered_write_ops and plan.requested_withdraw:
            return {
                **base,
                "intent": "withdrawn",
                "action": "reply",
                "reply": "采购办理已暂停。本轮未创建或更改采购申请。",
            }
        if plan.requested_quote:
            return {
                **base,
                "action": "reply",
                "reply": "请先核对采购草稿，再申请正式报价。本轮未取报价或提交申请。",
            }
        if plan.conversational_ops:
            op = plan.conversational_ops[0].op
            if op == "clarify_needed":
                if catalog_error is not None:
                    return _intake_stage_failure("start", "catalog", catalog_error)
                ask = proposal_ask(previous, catalog) or {
                    "type": "line",
                    "question": "请明确本轮需要怎样更改采购草稿。",
                    "options": [],
                }
                return issue(
                    {**base, "status": "clarify", "requirement": previous, "ask": ask}, interpreted
                )
            return {
                **base,
                "action": "reply",
                "reply": {
                    "chitchat": "你好！我可以帮你查询软件目录参考价、可复用席位与采购制度。",
                    "out_of_scope": "这个问题不在软件采购办理范围内。",
                }[op],
            }
        return base

    # Resolve a conflict against the real cached draft before the fallback can project edits.
    if body.unified and parent is not None:
        from apps.api.procurement import people

        lines = reduce_procurement_draft(proposal_base(previous), [], catalog=[]).draft.get(
            "lines", []
        )
        if lines and prefetched_catalog is None:
            try:
                prefetched_catalog = await _fetch_catalog(request, subject)
            except (ApprovalError, HTTPException, httpx.HTTPError, TimeoutError) as exc:
                catalog_error = exc
        catalog = prefetched_catalog or []
        if explicit_line_edit_conflict(body.content, lines, catalog=catalog):
            stage = "admission"
            try:
                await _admit_procurement_intake(subject, service)
                stage = "directory"
                directory = await people(subject, service.approvals)
                invalid = invalid_intake_snapshot(previous, catalog, directory)
                if invalid == "assignees":
                    return _intake_failure(
                        "start", "procurement_recipient_snapshot_invalid", recipient=True
                    )
                if any(
                    recipient_scope_blocked(text, directory) for text in (body.content, *history)
                ):
                    return _intake_failure(
                        "start", "procurement_recipient_scope_blocked", recipient=True
                    )
                stage = "catalog"
                if catalog_error is not None:
                    raise catalog_error
                if invalid == "item":
                    return {**_expired_intake(), "reason": "procurement_item_snapshot_invalid"}
            except (ApprovalError, HTTPException, httpx.HTTPError, TimeoutError) as exc:
                return _intake_stage_failure("start", stage, exc)
            return _intake_conflict_response(await conflict_inquiry())

    # Rules fallback when interpreter is not ready or returned None.
    if parent is None and not requirement_update(body.content).get("intent"):
        for earlier in history:
            previous = requirement_update(earlier, previous)
    rules_intent = requirement_update(body.content, previous).get("intent", "none")
    if body.unified and rules_intent == "none":
        if revocation_kind(body.content) == "purchase":
            return {
                "intent": "withdrawn",
                "status": "not_handled",
                "requirement": {},
                "ask": None,
                "action": "reply",
                "reply": "采购办理已暂停。本轮未创建或更改采购申请。",
            }
        if topic := procurement_inquiries.inquiry_topic(body.content, previous):
            payload = await procurement_inquiries.inquiry_result(
                procurement_inquiries.Inquiry(topic=topic, text=body.content, item_id=body.item_id),
                request,
                subject,
                service.approvals,
                allow_explicit_item=body.item_id is not None,
            )
            return {
                "intent": "none",
                "status": "not_handled",
                "requirement": {},
                "ask": None,
                "action": "inquiry",
                "inquiry": payload,
            }
    result = await _deterministic_procurement_intake(
        body.model_copy(
            update={"context": list(history), "item_id": None if parent else body.item_id}
        ),
        subject,
        service,
        request,
        previous=previous,
    )
    return issue(result) if body.unified or parent is not None else result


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

    model = bind_thinking_mode(model, body.thinking_mode)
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
        from core.assistant.procurement_conversation import stock_draft_condition
        from core.assistant.procurement_interpreter import INTAKE_CACHE

        intake = body.procurement_intake
        cached = (
            INTAKE_CACHE.get(subject.tenant, subject.id, intake.intake_key, content=intake.content)
            if intake.intake_key is not None
            else None
        )
        if stock_draft_condition(intake.content) and cached is None:
            raise ApprovalError(409, "assistant_procurement_intake_expired")
        bound = Conversations(service.approvals.on_connection(conn), service.adapters)
        result = await _deterministic_procurement_intake(
            intake, subject, bound, request, cached=cached
        )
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
    return {
        **result,
        "assistant_model": {"available": reason is None, "reason": reason},
        "supports_thinking_mode": reason is None
        and thinking_parameter(getattr(model, "provider", None)) is not None,
    }


@router.get("/{sid}")
async def get(sid: UUID, subject: SubjectDep, service: ConversationDep):
    return await service.get(subject, str(sid))


@router.get("/{sid}/seat-aftercare")
async def discover_seat_aftercare(
    sid: UUID,
    intent: seat_aftercare.Intent,
    subject: SubjectDep,
    service: ConversationDep,
    request_id: Annotated[str | None, Query(min_length=1, max_length=100)] = None,
):
    return await seat_aftercare.discover(service, subject, str(sid), intent, request_id)


@router.post("/{sid}/seat-rebind/preview")
async def preview_seat_rebind(
    sid: UUID,
    body: seat_aftercare.Selection,
    subject: SubjectDep,
    service: ConversationDep,
    inventory: InventoryDep,
    request: Request,
):
    return await seat_aftercare.preview_conversation(
        service, inventory, subject, str(sid), body, request.headers.get("authorization", "")
    )


@router.post("/{sid}/seat-rebind")
async def submit_seat_rebind(
    sid: UUID,
    body: seat_aftercare.RebindSubmit,
    key: Key,
    subject: SubjectDep,
    service: ConversationDep,
    inventory: InventoryDep,
):
    return await seat_aftercare.submit_conversation(
        service, inventory, subject, str(sid), str(key), body
    )


@router.post("/{sid}/seat-refunds/preview")
async def preview_seat_refund(
    sid: UUID,
    body: seat_refund_workflow.RefundSelection,
    subject: SubjectDep,
    service: ConversationDep,
):
    try:
        return await seat_refund_workflow.preview(service, subject, str(sid), body)
    except ApprovalError as exc:
        seat_refund_workflow.attach_allocation_recovery(exc, body.request_id)
        raise


@router.post("/{sid}/seat-refunds")
async def submit_seat_refund(
    sid: UUID,
    body: seat_refund_workflow.RefundSubmit,
    key: Key,
    subject: SubjectDep,
    service: ConversationDep,
):
    try:
        return await seat_refund_workflow.submit(service, subject, str(sid), key, body)
    except ApprovalError as exc:
        seat_refund_workflow.attach_allocation_recovery(exc, body.request_id)
        raise


@router.post("/{sid}/seat-refunds/{case_id}/refresh")
async def refresh_seat_refund(
    sid: UUID,
    case_id: UUID,
    subject: SubjectDep,
    service: ConversationDep,
):
    return await seat_refund_workflow.refresh_case(service, subject, str(sid), case_id)


@routing_router.get("/seat-refund-cases/{case_id}/stops/{seat_id}")
async def read_seat_refund_stop(
    case_id: UUID, seat_id: str, subject: SubjectDep, service: ApprovalDep
):
    return await seat_refund_workflow.read_stop(service, subject, case_id, seat_id)


@routing_router.post("/seat-refund-cases/{case_id}/stops/{seat_id}")
async def submit_seat_refund_stop(
    case_id: UUID,
    seat_id: str,
    body: seat_refund_workflow.StopSubmit,
    subject: SubjectDep,
    service: ApprovalDep,
    inventory: InventoryDep,
    request: Request,
):
    return await seat_refund_workflow.submit_stop(
        service,
        inventory,
        subject,
        case_id,
        seat_id,
        body,
        request.headers.get("authorization", ""),
    )


@router.get("/{sid}/unfinished")
async def unfinished_requests(sid: UUID, subject: SubjectDep, service: ConversationDep):
    from core.assistant.unfinished import unfinished

    return {"items": await unfinished(service, subject, str(sid))}


@router.post("/{sid}/procurement-draft/restore")
async def restore_procurement_draft(
    sid: UUID, body: ProcurementRestore, key: Key, subject: SubjectDep, service: ConversationDep
):
    return await draft_history.restore(service, subject, str(sid), str(key), body)


class ProcurementSuccessorDiscard(StrictModel):
    expected_version: int = Field(strict=True, ge=0)
    draft_turn_key: UUID


@router.post("/{sid}/procurement-successor-draft/discard")
async def discard_procurement_successor(
    sid: UUID,
    body: ProcurementSuccessorDiscard,
    key: Key,
    subject: SubjectDep,
    service: ConversationDep,
):
    return await successor_discard.discard(service, subject, str(sid), str(key), body)


def _stock_plan_error(exc, state):
    if exc.status not in {409, 503}:
        raise exc
    code = exc.detail
    status = code.removeprefix("assistant_procurement_")
    if exc.status == 503 and status == "inventory_incomplete":
        status = "inventory_unavailable"
    reasons = {
        "inventory_unavailable": "暂时无法核实可复用库存。",
        "condition_not_met": "当前库存或金额不满足原采购条件。",
        "assistant_observation_changed_new_proposal_required": "采购依据已变化，请重新查证。",
        "condition_unresolved": "请先明确采购条件。",
        "intent_withdrawn": "此采购意向已撤回。",
        "quantity_unresolved": "请先确认采购数量。",
        "budget_unresolved": "请先确认预算上限。",
        "assignees_pending": "请先确认使用人名单。",
        "item_required": "请先选择采购商品。",
        "draft_required": "尚无可用于计划的采购草稿。",
        "draft_requirement_changed": "采购草稿与当前需求不一致，请重新保存。",
        "clarification_required": (state.get("ask") or {}).get("question") or "请先补全采购需求。",
    }
    return {
        "status": status,
        "error_code": code,
        "reason": reasons.get(status, "暂时无法生成采购计划，请按当前需求检查后重试。"),
        "lines": [],
        "assignment_lines": [],
    }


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
    async with service.approvals.connection() as conn:
        row = await service.row(conn, subject, str(sid))
        if row["procurement_budget_summary"] and row["version"] == view["version"]:
            saved = service.open(subject, str(sid), row["procurement_budget_summary"])
            if saved["version"] == row["version"]:
                stock_plan = saved["summary"]
    from core.assistant.procurement_conversation import demand_lines

    draft_lines = demand_lines(state)
    if (
        stock_plan is None
        and not view["submissions"]
        and draft_lines
        and all(line.get("item_id") and line.get("quantity") for line in draft_lines)
        and len({line["item_id"] for line in draft_lines}) == len(draft_lines)
    ):
        try:
            _, _, _, stock_plan = await plan(service.approvals, subject, state, read_only=True)
        except ApprovalError as exc:
            stock_plan = _stock_plan_error(exc, state)
        assignments = stock_plan.get("assignment_lines", [])
        for assignment, line in zip(assignments, draft_lines, strict=False):
            if line_id := line.get("line_id"):
                assignment["line_id"] = line_id
    return {
        "version": view["version"],
        "self_id": subject.id,
        "people": people_view["items"],
        "department_id": people_view["department_id"],
        "catalog": [item.model_dump(mode="json") for item in catalog],
        "requests": [{"id": r["id"], "status": r["status"]} for r in requests],
        "licenses": licenses["items"],
        "requirement_state": state,
        "line_edit_allowed": view["line_edit_allowed"],
        "stock_plan": stock_plan,
        "mode": "structured",
        "effect": "read_only",
        "onboarding_batch": await onboarding_batches.get(service, subject, str(sid)),
    }


@router.post("/{sid}/turns")
async def turn(
    sid: UUID,
    body: EditTurn,
    subject: SubjectDep,
    service: ConversationDep,
    request: Request,
    model: InterpreterDep,
    aftercare_model: AftercareClassifierDep = None,
):
    if isinstance(service, Conversations):
        result = await service.turn(
            subject,
            str(sid),
            body,
            interpreter_model=model,
            aftercare_model=aftercare_model,
            settings=get_settings_dep(request),
            request=request,
        )
        from core.assistant.procurement_conversation import RECIPIENT_SCOPE_REPLY

        if result.get("procurement_reply") == RECIPIENT_SCOPE_REPLY:
            # The service has authorized this exact turn (including replay).
            # Read its sealed receipt without re-running either the model or OPA.
            async with service.approvals.connection() as conn:
                row = await (
                    await conn.execute(
                        "SELECT content FROM assistant_turns WHERE session_id=%s AND turn_key=%s",
                        (str(sid), str(body.turn_key)),
                    )
                ).fetchone()
            if row and (inquiry := service.open(subject, str(sid), row["content"]).get("inquiry")):
                result["inquiry"] = inquiry
        return result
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
    if view["business_type"] != "procurement":
        raise ApprovalError(409, draft_history.FIRST_REQUIRED)
    try:
        async with (
            service.approvals.session("assistant:" + sid, wait_for_lock=True) as (conn, _),
            conn.transaction(),
        ):
            row = await service.row(conn, subject, sid, lock=True)
            if await draft_history.has_submission(conn, sid):
                raise ApprovalError(409, draft_history.FIRST_REQUIRED)
            service.version(row, body.expected_version)
            service.version(row, view["version"])
            bound = service.approvals.on_connection(conn)
            state = await draft_history.active_requirement(
                service, conn, subject, sid, row["version"]
            )
            if body.quote:
                async for access in get_supplier_access(
                    request, get_settings_dep(request), subject
                ):
                    result = await quote_draft(bound, subject, state, access)
                summary = None
                if result["status"] == "over_budget":
                    summary = service.seal(
                        subject,
                        sid,
                        {
                            "version": row["version"],
                            "summary": {
                                k: result[k]
                                for k in ("status", "total_cents", "budget_cents", "excess_cents")
                            },
                        },
                    )
                if summary or row["procurement_budget_summary"]:
                    await conn.execute(
                        "UPDATE memory_sessions SET procurement_budget_summary=%s WHERE id=%s",
                        (summary, sid),
                    )
            else:
                _, _, _, result = await plan(bound, subject, state)
            previous = await (
                await conn.execute(
                    "SELECT payload FROM assistant_proposals WHERE session_id=%s "
                    "AND source_version >= %s ORDER BY revision DESC LIMIT 1",
                    (sid, view["active_since_version"]),
                )
            ).fetchone()
            if previous:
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
