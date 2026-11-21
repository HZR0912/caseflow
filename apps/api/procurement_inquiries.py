"""Stateless procurement consultation. No conversation, quote or request writes."""

import re
from collections import Counter
from contextlib import aclosing
from typing import Literal

import httpx
import psycopg
from core.assistant.procurement_goal import FUZZY, MONEY, QUANTITY, number
from core.assistant.queries import check_text
from core.errors import ApprovalError
from core.graph.contracts import StrictModel
from core.memory.organization import ensure_active_member
from core.policy.opa_client import PolicyQuery, PolicyResource
from core.procurement import policy as threshold_policy
from core.procurement import supplier
from core.rag.tokenizer import normalize, tokenize
from fastapi import APIRouter, HTTPException, Request
from pydantic import Field

from apps.api.approvals import ApprovalDep
from apps.api.auth import SubjectDep
from apps.api.policies import policy_read_decision, verified_excerpts
from apps.api.procurement import get_settings_dep, get_supplier_access, read_available_licenses

router = APIRouter(prefix="/v1/assistant", tags=["assistant"])
Topic = Literal["directory_price", "reusable_license", "policy"]
Status = Literal["found", "empty", "incomplete", "unavailable", "denied"]
REFERENCE = re.compile(
    r"(?:^|[，。！？；,!?;])\s*(?:那|这)(?:个|款|种|项|[0-9一两二三四五六七八九十])"
)
SKU = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*-seat(?![A-Za-z0-9_-])", re.I)
APPROVAL = re.compile(r"签字|谁(?:来|能|负责|可以)?(?:审|批)|审批|批准|复核|双审|门槛|阈值")
APPROVAL_SCOPE = re.compile(r"采购|购买|买软件|整单|财务|主管|金额|高额|门槛|阈值")
POLICY_GENERIC = {
    "公司",
    "制度",
    "条文",
    "原文",
    "规定",
    "规则",
    "软件",
    "采购",
    "席位",
    "许可",
    "管理",
    "办法",
    "需要",
    "可以",
    "是否",
    "怎么",
    "问问",
    "有关",
}


class Inquiry(StrictModel):
    topic: Topic
    text: str = Field(min_length=1, max_length=4000)
    item_id: str | None = Field(default=None, min_length=1, max_length=64)


def result(topic: Topic, status: Status, **payload) -> dict:
    return {
        "topic": topic,
        "status": status,
        "next_action": "ask" if status == "incomplete" else "none",
        **payload,
    }


async def authorize_procurement(service, subject):
    # Same active-member and approval.create checks as procurement assistant admission.
    async with service.connection() as conn:
        if not await ensure_active_member(conn, subject):
            raise ApprovalError(403, "assistant_org_membership_required")
    decision = await service.policy.authorize(
        PolicyQuery(
            subject=subject,
            action="approval.create",
            resource=PolicyResource(type="approval_request"),
        )
    )
    if decision.degraded:
        raise ApprovalError(503, "policy_unavailable")
    if not decision.allow:
        raise ApprovalError(403, "assistant_business_scope_revoked")


def price_result(body: Inquiry, catalog: list[supplier.CatalogItem]) -> dict:
    text = normalize(body.text)
    matched = [
        item
        for item in catalog
        if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(item.item_id)}(?![A-Za-z0-9_-])", text, re.I)
        or item.name in text
        or (item.name.endswith("席位") and item.name.removesuffix("席位") in text)
    ]
    if not matched and body.item_id and REFERENCE.search(text):
        matched = [item for item in catalog if item.item_id == body.item_id]
    if not matched:
        return result(body.topic, "empty")
    quantities = {number(match[1]) for match in QUANTITY.finditer(text)}
    quantity = next(iter(quantities), 1)
    if len(matched) != 1 or FUZZY.search(text) or len(quantities) > 1 or not 1 <= quantity <= 1000:
        return result(body.topic, "incomplete")
    item = matched[0]
    return result(
        body.topic,
        "found",
        item={"item_id": item.item_id, "name": item.name},
        quantity=quantity,
        unit_price_cents=item.unit_price_cents,
        estimate_cents=item.unit_price_cents * quantity,
        currency=item.currency,
    )


async def inventory_result(body: Inquiry, subject, service) -> dict:
    mentions = {match.group().lower() for match in SKU.finditer(normalize(body.text))}
    if len(mentions) > 1 or (body.item_id and mentions and body.item_id not in mentions):
        return result(body.topic, "incomplete")
    item_id = body.item_id or next(iter(mentions), None)
    licenses, complete = await read_available_licenses(subject, service, item_id=item_id)
    if not complete:
        return result(body.topic, "incomplete")
    counts = Counter()
    for license in licenses:
        counts[license["item_id"]] += license["available"]
    if not counts:
        return result(body.topic, "empty")
    return result(
        body.topic,
        "found",
        items=[{"item_id": sku, "available": count} for sku, count in sorted(counts.items())],
    )


async def policy_result(body: Inquiry, request, subject, service) -> dict:
    decision = await policy_read_decision(request, subject)
    if decision.degraded:
        return result(body.topic, "unavailable")
    if not decision.allow:
        return result(body.topic, "denied")
    text = normalize(body.text)
    approval = bool(APPROVAL.search(text) and (APPROVAL_SCOPE.search(text) or MONEY.search(text)))
    approval = approval and not re.search(r"退款|退费|退订", text)
    terms = set(tokenize(text)) - POLICY_GENERIC

    def relevant(chunk):
        if chunk.doc_key != "procurement-seat":
            return False
        heading = chunk.section_path.rsplit(" > ", 1)[-1]
        if approval:
            return "采购金额分级" in heading
        heading_terms = set(tokenize(heading)) - POLICY_GENERIC
        return bool(heading_terms & terms) or len(terms & set(tokenize(chunk.text))) >= 2

    try:
        items = await verified_excerpts(
            "采购金额分级" if approval else text, subject, select=relevant
        )
    except HTTPException as exc:
        if exc.status_code in (404, 409):
            return result(body.topic, "incomplete")
        raise
    if not items:
        return result(body.topic, "empty")
    payload = {"items": items}
    if approval:
        async with service.connection() as conn:
            threshold, version = await threshold_policy.current_threshold(conn, subject.tenant)
        payload["approval_threshold"] = {"threshold_cents": threshold, "policy_version": version}
    return result(body.topic, "found", **payload)


@router.post("/inquiries")
async def inquire(body: Inquiry, request: Request, subject: SubjectDep, service: ApprovalDep):
    check_text(body.model_dump(exclude_none=True))
    try:
        if body.topic == "policy":
            return await policy_result(body, request, subject, service)
        await authorize_procurement(service, subject)
        if body.topic == "reusable_license":
            return await inventory_result(body, subject, service)
        async with aclosing(
            get_supplier_access(request, get_settings_dep(request), subject)
        ) as access:
            buyer = await anext(access)
            catalog = await supplier.catalog(buyer.client, buyer.base_url, buyer.bearer)
        return price_result(body, catalog)
    except ApprovalError as exc:
        if exc.status == 403:
            return result(body.topic, "denied")
        if exc.status == 503:
            return result(body.topic, "unavailable")
        raise
    except (httpx.TransportError, psycopg.Error):
        return result(body.topic, "unavailable")
