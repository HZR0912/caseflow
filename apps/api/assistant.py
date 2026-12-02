"""Owned D2 conversations; original business authorization and execution remain authoritative."""

from contextlib import aclosing
from typing import Annotated
from uuid import UUID, uuid4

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


def interpreter_model(request: Request):
    from core.assistant.procurement_interpreter import ProcurementInterpreterModel

    return ProcurementInterpreterModel(get_settings_dep(request))


InterpreterDep = Annotated[ConfiguredModel, Depends(interpreter_model)]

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
    from core.assistant.procurement_conversation import (
        RECIPIENT_SCOPE_REPLY,
        invalid_intake_snapshot,
    )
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
        try:
            await service.admit(subject, "procurement")
        except (ApprovalError, HTTPException) as exc:
            status = exc.status if isinstance(exc, ApprovalError) else exc.status_code
            if status in (401, 403):
                return {
                    "intent": "start",
                    "status": "forbidden",
                    "requirement": {},
                    "ask": {
                        "type": "permission",
                        "question": "当前身份无权办理采购，本轮未创建申请。",
                        "options": [],
                    },
                }
            return {**result, "status": "unavailable"}
        try:
            group_request = intent == "start" and has_department_roster_request(body.content)
            directory = await (procurement_chat_directory if group_request else people)(
                subject, service.approvals
            )
            if any(recipient_scope_blocked(text, directory) for text in cached.texts):
                return {
                    "intent": intent,
                    "status": "forbidden",
                    "requirement": {},
                    "ask": {"type": "assignees", "question": RECIPIENT_SCOPE_REPLY, "options": []},
                }
            catalog = await _fetch_catalog(request, subject)
            invalid = invalid_intake_snapshot(state, catalog, directory)
            if invalid == "assignees":
                return {
                    "intent": intent,
                    "status": "forbidden",
                    "requirement": {},
                    "ask": {"type": "assignees", "question": RECIPIENT_SCOPE_REPLY, "options": []},
                }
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
                result["inventory"] = await check_condition(service.approvals, subject, state)
                if result["inventory"]["available"] < result["inventory"]["required"]:
                    return {**result, "status": "condition_not_met"}
        except (ApprovalError, HTTPException) as exc:
            status = exc.status if isinstance(exc, ApprovalError) else exc.status_code
            return {**result, "status": "forbidden" if status in (401, 403) else "unavailable"}
        except (httpx.HTTPError, TimeoutError):
            return {**result, "status": "unavailable"}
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
    try:
        await service.admit(subject, "procurement")
    except (ApprovalError, HTTPException) as exc:
        status = exc.status if isinstance(exc, ApprovalError) else exc.status_code
        if status in (401, 403):
            return {
                "intent": "start",
                "status": "forbidden",
                "requirement": {},
                "ask": {
                    "type": "permission",
                    "question": "当前身份无权办理采购，本轮未创建申请。",
                    "options": [],
                },
            }
        return {**result, "status": "unavailable"}
    try:
        group_request = intent == "start" and has_department_roster_request(body.content)
        directory = await (procurement_chat_directory if group_request else people)(
            subject, service.approvals
        )
        recipient_texts = (
            (body.content, *body.context) if previous or body.unified else (body.content,)
        )
        if any(recipient_scope_blocked(text, directory) for text in recipient_texts):
            return {
                "intent": intent,
                "status": "forbidden",
                "requirement": {},
                "ask": {"type": "assignees", "question": RECIPIENT_SCOPE_REPLY, "options": []},
            }
        if ask and not group_request:
            return {**result, "status": "clarify", "ask": ask}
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
            if ask := _intake_requirement_ask(state):
                return {**result, "status": "clarify", "ask": ask}
            if invalid_intake_snapshot(state, catalog, directory) == "assignees":
                return {
                    "intent": intent,
                    "status": "forbidden",
                    "requirement": {},
                    "ask": {"type": "assignees", "question": RECIPIENT_SCOPE_REPLY, "options": []},
                }
            if invalid_intake_snapshot(state, catalog, directory) == "item":
                return _expired_intake()
        if body.unified and not state.get("item_id") and not state.get("lines"):
            return {**result, "status": "clarify", "ask": _missing_intake_ask(state, catalog)}
        if intent == "conditional":
            if len(matches) != 1 and not state.get("item_id"):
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


@routing_router.post("/procurement-intake")
async def procurement_intake(
    body: ProcurementIntake,
    subject: SubjectDep,
    service: ConversationDep,
    request: Request,
    model: InterpreterDep,
):
    from core.assistant.procurement_conversation import (
        RECIPIENT_SCOPE_REPLY,
        invalid_intake_snapshot,
        requests_draft_quote,
    )
    from core.assistant.procurement_dialogue import (
        apply_procurement_turn,
        has_department_roster_request,
        merge_interpreted_procurement,
        recipient_scope_blocked,
        resolve_interpreted_recipients,
        revocation_kind,
    )
    from core.assistant.procurement_draft import check_condition
    from core.assistant.procurement_goal import catalog_matches, requirement_update
    from core.assistant.procurement_interpreter import (
        INTAKE_CACHE,
        ProcurementInterpreter,
        is_affirmative_only,
        is_short_chitchat,
    )

    from apps.api import procurement_inquiries
    from apps.api.procurement import people, procurement_chat_directory

    service.safe(body.model_dump(mode="json"))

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
    if parent is None and not requirement_update(body.content).get("intent"):
        for earlier in history:
            previous = requirement_update(earlier, previous)
    rules_state = requirement_update(body.content, previous)
    rules_intent = rules_state.get("intent", "none")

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

    interpreted = None
    prefetched_catalog: list[dict] | None = None
    if not revoked and (body.unified or rules_intent == "none") and model.readiness() is None:
        try:
            prefetched_catalog = await _fetch_catalog(request, subject)
        except (ApprovalError, HTTPException, httpx.HTTPError, TimeoutError):
            prefetched_catalog = []
        recent = [{"user": item} for item in history] if history else None
        interpreter = ProcurementInterpreter(model, service.approvals, get_settings_dep(request))
        interpreted = await interpreter.interpret(
            body.content,
            catalog=prefetched_catalog,
            scoreboard=previous or None,
            recent_turns=recent,
        )

    if interpreted is not None:
        action = interpreted.action
        if action == "procurement_withdraw" or (
            (rules_intent == "conditional" or rules_state.get("reuse") == "required")
            and action not in {"procurement_apply", "clarify"}
        ):
            interpreted = None

    if interpreted is not None:
        action = interpreted.action
        if action in {"inquiry_price", "inquiry_policy", "inquiry_reusable"}:
            topic = {
                "inquiry_price": "directory_price",
                "inquiry_policy": "policy",
                "inquiry_reusable": "reusable_license",
            }[action]
            target_item = interpreted.item_id or body.item_id
            payload = await procurement_inquiries.inquiry_result(
                procurement_inquiries.Inquiry(topic=topic, text=body.content, item_id=target_item),
                request,
                subject,
                service.approvals,
                allow_explicit_item=target_item is not None,
            )
            return {
                "intent": "none",
                "status": "not_handled",
                "requirement": {},
                "ask": None,
                "action": "inquiry",
                "inquiry": payload,
            }
        if action == "chitchat":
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
        if action == "out_of_scope":
            return {
                "intent": "none",
                "status": "not_handled",
                "requirement": {},
                "ask": None,
                "action": "reply",
                "reply": (
                    "这个问题不在软件采购办理范围内。我可以帮你查询软件目录参考价、"
                    "可复用席位、采购制度，或办理软件采购申请。"
                ),
            }
        if action == "other_business":
            biz = interpreted.other_business
            caps = await service.capabilities(subject)
            can_start = bool((caps.get(biz) or {}).get("can_start"))
            label = _OTHER_BUSINESS_LABELS.get(biz, biz)
            message = (
                f"你的需求属于{label}业务，请切换到对应入口办理，未创建采购会话。"
                if can_start
                else f"你的需求属于{label}业务，当前身份无权发起该业务，未创建采购会话。"
            )
            return {
                "intent": "none",
                "status": "not_handled",
                "requirement": {},
                "ask": None,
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
        if action == "procurement_quote":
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
        # procurement_apply / clarify: admit first, then recipient scope, then deterministic merge.
        intent = rules_intent if rules_intent in {"start", "conditional"} else "start"
        try:
            await service.admit(subject, "procurement")
        except (ApprovalError, HTTPException) as exc:
            status = exc.status if isinstance(exc, ApprovalError) else exc.status_code
            if status in (401, 403):
                return {
                    "intent": "start",
                    "status": "forbidden",
                    "requirement": {},
                    "ask": {
                        "type": "permission",
                        "question": "当前身份无权办理采购，本轮未创建申请。",
                        "options": [],
                    },
                }
            return {"intent": intent, "status": "unavailable", "requirement": {}, "ask": None}

        try:
            group_request = intent == "start" and has_department_roster_request(body.content)
            directory = await (procurement_chat_directory if group_request else people)(
                subject, service.approvals
            )
            resolved_assignees, interpreted_blocked = resolve_interpreted_recipients(
                interpreted.recipients, directory, subject.id
            )
            recipient_texts = (body.content, *history)
            if interpreted_blocked or any(
                recipient_scope_blocked(text, directory) for text in recipient_texts
            ):
                return {
                    "intent": intent,
                    "status": "forbidden",
                    "requirement": {},
                    "ask": {"type": "assignees", "question": RECIPIENT_SCOPE_REPLY, "options": []},
                }
            catalog = (
                prefetched_catalog if prefetched_catalog else await _fetch_catalog(request, subject)
            )
            if parent is not None:
                invalid = invalid_intake_snapshot(previous, catalog, directory)
                if invalid == "assignees":
                    return {
                        "intent": intent,
                        "status": "forbidden",
                        "requirement": {},
                        "ask": {
                            "type": "assignees",
                            "question": RECIPIENT_SCOPE_REPLY,
                            "options": [],
                        },
                    }
                if invalid == "item":
                    return _expired_intake()
            seed = dict(previous)
            if (
                body.item_id
                and parent is None
                and any(item["item_id"] == body.item_id for item in catalog)
            ):
                seed.setdefault("item_id", body.item_id)
            if not seed.get("item_id") and not interpreted.item_id:
                for text in (body.content, *reversed(body.context)):
                    matches = catalog_matches(text, catalog)
                    if len(matches) == 1:
                        seed["item_id"] = matches[0]["item_id"]
                        break
            state = apply_procurement_turn(
                body.content,
                seed,
                catalog=catalog,
                directory=directory,
                subject_id=subject.id,
                started=True,
            )
            state = merge_interpreted_procurement(
                state,
                previous,
                interpreted,
                text=body.content,
                catalog=catalog,
                resolved_assignees=resolved_assignees,
            )
            intent = state.get("intent", "start")
            result = {"intent": intent, "status": "not_handled", "requirement": state, "ask": None}

            if ask := _intake_requirement_ask(state):
                return issue({**result, "status": "clarify", "ask": ask}, interpreted)
            if action == "clarify" and (missing_ask := _missing_intake_ask(state, catalog)):
                return issue({**result, "status": "clarify", "ask": missing_ask}, interpreted)
            if intent == "conditional":
                if not state.get("item_id"):
                    return issue(
                        {
                            **result,
                            "status": "clarify",
                            "ask": {
                                "type": "item",
                                "question": "还差采购商品，请问要核对哪款商品的可复用许可？",
                                "options": [
                                    {"value": item["item_id"], "label": item["name"]}
                                    for item in catalog
                                ],
                            },
                        },
                        interpreted,
                    )
                result["inventory"] = await check_condition(service.approvals, subject, state)
                if result["inventory"]["available"] < result["inventory"]["required"]:
                    return {**result, "status": "condition_not_met"}
        except (ApprovalError, HTTPException) as exc:
            status = exc.status if isinstance(exc, ApprovalError) else exc.status_code
            return {
                "intent": intent,
                "status": "forbidden" if status in (401, 403) else "unavailable",
                "requirement": {},
                "ask": None,
            }
        except (httpx.HTTPError, TimeoutError):
            return {"intent": intent, "status": "unavailable", "requirement": {}, "ask": None}

        return issue({**result, "status": "ready"}, interpreted)

    # Rules fallback when interpreter is not ready or returned None.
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
        from core.assistant.procurement_interpreter import INTAKE_CACHE

        intake = body.procurement_intake
        cached = (
            INTAKE_CACHE.get(subject.tenant, subject.id, intake.intake_key, content=intake.content)
            if intake.intake_key is not None
            else None
        )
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
    async with service.approvals.connection() as conn:
        row = await service.row(conn, subject, str(sid))
        if row["procurement_budget_summary"] and row["version"] == view["version"]:
            saved = service.open(subject, str(sid), row["procurement_budget_summary"])
            if saved["version"] == row["version"]:
                stock_plan = saved["summary"]
    if (
        stock_plan is None
        and state.get("reuse")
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
async def turn(
    sid: UUID,
    body: Turn,
    subject: SubjectDep,
    service: ConversationDep,
    request: Request,
    model: InterpreterDep,
):
    if isinstance(service, Conversations):
        return await service.turn(
            subject,
            str(sid),
            body,
            interpreter_model=model,
            settings=get_settings_dep(request),
        )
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
