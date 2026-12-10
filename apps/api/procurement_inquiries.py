"""Stateless procurement consultation. No conversation, quote or request writes."""

import re
from collections import Counter
from contextlib import aclosing
from typing import Literal

import httpx
import psycopg
from core.assistant.procurement_goal import FUZZY, MONEY, UNITS, is_draft_request, number
from core.assistant.queries import check_text
from core.errors import ApprovalError
from core.graph.contracts import StrictModel
from core.memory.organization import ensure_active_member
from core.policy.opa_client import PolicyQuery, PolicyResource
from core.procurement import policy as threshold_policy
from core.procurement import supplier
from core.rag.query_context import MAX_QUERY_LENGTH, rewrite_policy_query
from core.rag.tokenizer import normalize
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
    r"(?:那|这)(?:个|款|种|项|[0-9一两二三四五六七八九十])|剩下那(?:个|款|种|项)|另一(?:个|款|种|项)"
)
OTHER_ITEM = re.compile(r"剩下那(?:个|款|种|项)|(?:另|另外)一(?:个|款|种|项)")
ALL_ITEMS = re.compile(r"分别|各自|两款|这两[个款种]|那两[个款种]|都(?:有|还|查|看)")
PRICE_QUANTITY = r"[+\-−]?[0-9]+(?:[,.][0-9]+)*|[一两二三四五六七八九十]"
VALID_QUANTITY = re.compile(r"[0-9]+|[1-9][0-9]{0,2}(?:,[0-9]{3})+|[一两二三四五六七八九十]")
QUANTITIES = re.compile(rf"(?<![0-9.])({PRICE_QUANTITY})\s*{UNITS}")
BARE_QUANTITY = re.compile(rf"(?:那|那么)?\s*(?:{PRICE_QUANTITY})\s*席(?:位)?\s*[呢吗]?[?。!]*")
QUANTITY_ANSWER = re.compile(rf"(?:{PRICE_QUANTITY})\s*席(?:位)?[。!]*")
BROWSE = re.compile(
    r"采购目录|商品目录|软件目录|目录里|"
    r"(?:有|列出|看看|浏览|查看)(?:哪[些款]|什么|所有|全部)?(?:可采购|可购买|可买)?"
    r"(?:的软件|的商品|商品|软件|产品|席位)[?。!]*$|"
    r"(?:哪些|什么)(?:软件|商品|产品|席位).{0,12}(?:采购|购买|能买|可买)"
)
COMPARE = re.compile(r"比价|比较|对比|哪(?:个|款|种).{0,6}(?:便宜|贵|划算)|差价|贵多少|便宜多少")
PRICE = re.compile(r"多少钱|什么价|什么价格|什么单价|什么报价|单价|目录价|估算|问价|询价|价格|报价")
TOTAL = re.compile(r"合计|总价|(?:整单|总共|一共|加起来).{0,8}(?:多少|费用|金额|钱|估算|报价)")
STOCK = re.compile(r"库存|空席|空闲(?:席位|许可)?|可复用|可用(?:席位|许可)|剩余(?:席位|许可)")
STOCK_QUESTION = re.compile(
    r"有没有|有无|还有|有.{0,12}(?:吗|[?])|多少|几席|哪些|能否|能不能|看看|查|够不够|呢"
)
TOPUP_REVOCATION = re.compile(
    r"(?:请\s*)?(?:撤回|取消|收回)\s*(?:之前的)?(?:补买|补购|新购)(?:授权)?"
)
WRITE_INTENT = re.compile(
    r"(?:帮我|给我|替我|我要|我想|请(?:帮忙)?|确认)\s*(?:办理|买|购买|采购|下单|提交|变更|追加|补买|撤回)|"
    r"(?:^|[,。;!])\s*(?:(?:再|直接)?(?:买|购买|采购|办理)\s*(?:[0-9一两二三四五六七八九十]|\S+-seat)|"
    r"(?:请)?(?:把|将).{0,30}(?:改为|改成|调整为)|(?:提交|撤回|确认|改单|下单|追加|补买))"
)
CONTEXT_PRICE = re.compile(
    rf"(?:请|麻烦)?\s*(?:帮我)?\s*(?:查一下|估算一下|算一下|算算|问一下)?\s*"
    rf"(?:(?:{PRICE_QUANTITY})\s*席(?:位)?\s*)?(?:需要|要|的)?\s*"
    r"(?:多少钱|什么价|单价|价格|目录价|报价|估算|问价|询价)\s*(?:多少|呢|吗|是?多少(?:钱)?)?[?。!]*"
)
SKU = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*-seat(?![A-Za-z0-9_-])", re.I)
APPROVAL = re.compile(r"签字|谁(?:来|能|负责|可以)?(?:审|批)|审批|批准|复核|双审|门槛|阈值")
APPROVAL_SCOPE = re.compile(r"采购|购买|买软件|整单|财务|主管|金额|高额|门槛|阈值")
AMOUNT_SECTION = "采购金额分级"
POLICY_PREAMBLE = r"(?:(?:请问|请说明|想问|顺便问(?:一下|下)?)\s*[, :]?\s*)?"
PROCUREMENT_SCOPE = re.compile(
    rf"(?:软件|席位)(?:的)?(?:采购|购买)|(?:采购|购买|买)\s*(?:软件|席位|许可|订阅)|"
    rf"^{POLICY_PREAMBLE}(?:采购|整单)(?=的?(?:审批|金额|高额|总价|总额|门槛|阈值))"
)
APPROVAL_AMOUNT = re.compile(r"金额|高额|总价|总额|多少(?:钱|元)")
APPROVAL_LIMIT = r"审批(?:的)?(?:金额)?(?:门槛|阈值)"
OTHER_APPROVAL_SCOPE = re.compile(
    r"报销|退款|退费|退订|差旅|入职|离职|库存|空席|"
    r"席位(?:上限|数量|限制|门槛)|时限|期限|多久|有效期|准入|资质"
)
AMOUNT_CITATION = re.compile(rf"(?: · | > )(?:第\s*\d+\s*条\s+)?{AMOUNT_SECTION}（[^）]+）$")
BLOCKED_PROCUREMENT_POLICY_QUERY = "软件采购金额分级与审批制度原文"
POLICY_ASK = re.compile(
    r"^(?:(?:另外|另|顺便|同时|也|还)\s*)?(?:我\s*)?(?:想|要|请)?\s*"
    r"(?:问|咨询|了解|查|说明|解释|告知)(?:一下|下)?\s*[, :]?\s*"
)
POLICY_QUESTION_END = re.compile(
    r"(?:多少(?:钱|元)?|什么|几(?:档|级|元)|怎么(?:分级|划分|算)|吗|呢)$"
)
NON_REQUESTED_POLICY = re.compile(
    r"(?:别|不(?:用|必|要|想|需要)|无需|先不|暂不)\s*(?:再|去|帮我)?\s*"
    r"(?:查|问|咨询|了解|说明|回答|管)|"
    r"问过|转述|引用|听说|(?:同事|别人|有人|他们|对方|他|她)[^,]{0,12}(?:问|说|提到|想知道)"
)
POLICY_QUOTE = re.compile(r"“[^”]*”|「[^」]*」|『[^』]*』|‘[^’]*’|\"[^\"]*\"|'[^']*'")


class Inquiry(StrictModel):
    topic: Topic
    text: str = Field(min_length=1, max_length=4000)
    item_id: str | None = Field(default=None, min_length=1, max_length=64)


def inquiry_topic(
    text: str, state: dict, *, inquiry_context: dict | None = None, previous_text: str | None = None
) -> Topic | None:
    """Classify read-only procurement questions without fetching facts."""
    text = normalize(text)
    if is_draft_request(text):
        return None
    stock = bool(STOCK.search(text) and STOCK_QUESTION.search(text))
    if any(
        WRITE_INTENT.search(clause)
        and not (stock and TOPUP_REVOCATION.fullmatch(clause.strip()))
        and not (PRICE.search(clause) or TOTAL.search(clause) or STOCK_QUESTION.search(clause))
        for clause in re.split(r"(?<![0-9]),|,(?![0-9])|[。;!?]", text)
    ):
        return None
    if stock:
        return "reusable_license"
    if BROWSE.search(text) or PRICE.search(text) or TOTAL.search(text) or COMPARE.search(text):
        return "directory_price"
    if BARE_QUANTITY.fullmatch(text) and (
        state.get("item_id")
        or (inquiry_context and inquiry_context.get("topic") != "policy")
        or bounded_previous(previous_text, state)
    ):
        if QUANTITY_ANSWER.fullmatch(text) and (
            state.get("quantity_pending")
            or any(line.get("quantity_pending") for line in state.get("lines", []))
        ):
            return None
        return "directory_price"
    if rewrite_policy_query(text, bounded_policy_history(previous_text, inquiry_context)):
        return "policy"
    if approval_question(text) and re.search(r"[?吗]|制度|规定|条款", text):
        return "policy"
    return None


def approval_question(text: str) -> bool:
    return bool(
        APPROVAL.search(text)
        and (APPROVAL_SCOPE.search(text) or MONEY.search(text))
        and not re.search(r"退款|退费|退订", text)
    )


def amount_approval_question(text: str) -> bool:
    if OTHER_APPROVAL_SCOPE.search(text):
        return False
    if PROCUREMENT_SCOPE.search(text):
        return bool(
            AMOUNT_SECTION in text
            or re.search(APPROVAL_LIMIT, text)
            or (APPROVAL.search(text) and (APPROVAL_AMOUNT.search(text) or MONEY.search(text)))
        )
    # In the procurement policy endpoint, an unqualified approval threshold can refer
    # to amount grading; neither "审批" nor "门槛" alone is enough.
    return (
        re.fullmatch(rf"{POLICY_PREAMBLE}{APPROVAL_LIMIT}\s*(?:是?多少|是什么|呢)?[?。!]*", text)
        is not None
    )


def explicit_amount_approval_inquiry(text: str) -> str | None:
    """Identify an independent, affirmative amount-policy ask in the current turn only."""
    text = POLICY_QUOTE.sub("…", normalize(text))
    for sentence in re.split(r"[。;!?]", text):
        if NON_REQUESTED_POLICY.search(sentence):
            continue
        # Try the full sentence and comma-delimited tails; a separate ask can follow a write.
        # Preserve commas inside amounts and the gap between a prompt and its question.
        offsets = (0, *(m.end() for m in re.finditer(r"(?<![0-9]),|,(?![0-9])", sentence)))
        for offset in offsets:
            clause = sentence[offset:].strip()
            question, prompted = POLICY_ASK.subn("", clause, count=1)
            if (
                (prompted or POLICY_QUESTION_END.search(question))
                and not WRITE_INTENT.search(question)
                and amount_approval_question(question)
            ):
                return BLOCKED_PROCUREMENT_POLICY_QUERY
    return None


def bounded_policy_history(text, context) -> str | None:
    if (context or {}).get("topic") != "policy" or not (
        isinstance(text, str) and 0 < len(text) <= MAX_QUERY_LENGTH
    ):
        return None
    try:
        check_text(text)
    except ApprovalError:
        return None
    return text


def bounded_previous(text, state):
    return (
        text
        if isinstance(text, str)
        and 0 < len(text) <= 4000
        and inquiry_topic(text, state) in {"directory_price", "reusable_license"}
        else None
    )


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


def price_entry(item: supplier.CatalogItem, quantity: int) -> dict:
    return dict(
        item={"item_id": item.item_id, "name": item.name},
        quantity=quantity,
        unit_price_cents=item.unit_price_cents,
        estimate_cents=item.unit_price_cents * quantity,
        currency=item.currency,
    )


def catalog_matches(text, catalog):
    positions = []
    for item in catalog:
        name = re.escape(normalize(item.name).removesuffix("席位") or item.name)
        sku = rf"(?<![A-Za-z0-9_-]){re.escape(item.item_id)}(?![A-Za-z0-9_-])"
        alias = r"|(?<![A-Za-z0-9_-])ci\s*席位" if item.item_id == "ci-seat" else ""
        if mention := re.search(rf"{sku}|{name}{alias}", text, re.I):
            positions.append((mention.start(), item))
    return [item for _, item in sorted(positions, key=lambda pair: pair[0])]


def price_result(
    body: Inquiry,
    catalog: list[supplier.CatalogItem],
    *,
    default_quantity: int = 1,
    order_lines: list[dict] | None = None,
    allow_explicit_item: bool = False,
) -> dict:
    text = normalize(body.text)
    matched = catalog_matches(text, catalog)
    unknown_skus = {m[0].lower() for m in SKU.finditer(text)} - {
        item.item_id.lower() for item in matched
    }
    if unknown_skus:
        return result(body.topic, "incomplete" if matched or COMPARE.search(text) else "empty")
    if COMPARE.search(text) and len(matched) != 2:
        return result(body.topic, "incomplete")
    if not matched and BROWSE.search(text) and catalog:
        return result(body.topic, "found", items=[price_entry(item, 1) for item in catalog])
    if not matched and order_lines and not re.search(r"换|另外|其他|别的", text):
        by_id = {item.item_id: item for item in catalog}
        prices = []
        for line in order_lines:
            item, quantity = by_id.get(line.get("item_id")), line.get("quantity")
            if (
                item is None
                or type(quantity) is not int
                or not 1 <= quantity <= 1000
                or line.get("quantity_pending")
            ):
                return result(body.topic, "incomplete")
            prices.append(price_entry(item, quantity))
        return result(body.topic, "found", items=prices)
    if (
        not matched
        and body.item_id
        and (
            allow_explicit_item
            or REFERENCE.search(text)
            or BARE_QUANTITY.fullmatch(text)
            or CONTEXT_PRICE.fullmatch(text)
            or (TOTAL.search(text) and not re.search(r"换|另外|其他|别的", text))
        )
    ):
        matched = [item for item in catalog if item.item_id == body.item_id]
    if not matched:
        return result(body.topic, "empty")

    spans = [match[1] for match in QUANTITIES.finditer(text)]
    qty_fuzzy_text = re.sub(
        r"(?:大概|大约)(?=\s*(?:多少|什么价|需要多少|要多少|费用|金额|钱|价格))",
        "",
        text,
    )
    if FUZZY.search(qty_fuzzy_text) or any(not VALID_QUANTITY.fullmatch(span) for span in spans):
        return result(body.topic, "incomplete")
    quantities = {number(span.replace(",", "")) for span in spans}
    if len(matched) == 2 and (not spans or (len(spans) == 1 and "各" in text)):
        quantity = next(iter(quantities), 1)
        if 1 <= quantity <= 1000:
            return result(body.topic, "found", items=[price_entry(i, quantity) for i in matched])
    if len(matched) != 1 or len(quantities) > 1:
        return result(body.topic, "incomplete")
    item = matched[0]
    line = next((line for line in order_lines or [] if line.get("item_id") == item.item_id), None)
    if quantities:
        quantity = quantities.pop()
    elif line is not None:
        quantity = None if line.get("quantity_pending") else line.get("quantity")
    else:
        quantity = default_quantity if item.item_id == body.item_id else 1
    if type(quantity) is not int or not 1 <= quantity <= 1000:
        return result(body.topic, "incomplete")
    return result(body.topic, "found", **price_entry(item, quantity))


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


async def scoped_inventory(body, subject, service, item_ids):
    if not item_ids:
        return await inventory_result(body, subject, service)
    items = []
    for sku in item_ids:
        licenses, complete = await read_available_licenses(subject, service, item_id=sku)
        if not complete:
            return result(body.topic, "incomplete")
        items.append({"item_id": sku, "available": sum(row["available"] for row in licenses)})
    return result(body.topic, "found", items=items)


def recent_items(context, previous_text, catalog):
    context = context or {}
    ids = list(
        dict.fromkeys(
            sku
            for sku in context.get("item_ids", [])[:5]
            if isinstance(sku, str) and SKU.fullmatch(sku)
        )
    )
    selected = context.get("selected_item_id")
    if not ids and previous_text:
        ids = [item.item_id for item in catalog_matches(normalize(previous_text), catalog)][:5]
        selected = ids[0] if len(ids) == 1 else None
    return ids, selected if selected in ids else None


def referenced_items(text, ids, selected):
    if OTHER_ITEM.search(text):
        others = [sku for sku in ids if sku != selected]
        return others if selected and len(others) == 1 else []
    if ALL_ITEMS.search(text) and ids:
        return ids
    return [selected] if selected else []


def next_context(topic, prior_ids, matched_ids):
    if not matched_ids:
        return None
    ids = prior_ids if len(matched_ids) == 1 and matched_ids[0] in prior_ids else matched_ids
    return {
        "topic": topic,
        "item_ids": ids[:5],
        "selected_item_id": matched_ids[0] if len(matched_ids) == 1 else None,
    }


async def policy_result(body: Inquiry, request, subject, service, *, history=None) -> dict:
    decision = await policy_read_decision(request, subject)
    if decision.degraded:
        return result(body.topic, "unavailable")
    if not decision.allow:
        return result(body.topic, "denied")
    rewritten = rewrite_policy_query(body.text, history)
    approval = amount_approval_question(normalize(rewritten or body.text))
    extra = AMOUNT_SECTION if approval else rewritten
    try:
        items = await verified_excerpts(
            body.text,
            subject,
            request=request,
            doc_keys=["procurement-seat"],
            extra_queries=(extra,) if extra else None,
        )
    except HTTPException as exc:
        if exc.status_code == 503:
            return result(body.topic, "unavailable")
        if exc.status_code in (404, 409):
            return result(body.topic, "incomplete")
        raise
    if approval:
        # verified_excerpts checks the source span and only searches effective versions.
        items = [item for item in items if AMOUNT_CITATION.search(item["citation"])]
    if not items:
        return result(body.topic, "empty")
    payload = {"items": items}
    if approval:
        async with service.connection() as conn:
            threshold, version = await threshold_policy.current_threshold(conn, subject.tenant)
        payload["approval_threshold"] = {"threshold_cents": threshold, "policy_version": version}
    return result(body.topic, "found", **payload)


async def read_catalog(request, subject):
    async with aclosing(get_supplier_access(request, get_settings_dep(request), subject)) as access:
        buyer = await anext(access)
        return await supplier.catalog(buyer.client, buyer.base_url, buyer.bearer)


async def inquiry_result(
    body,
    request,
    subject,
    service,
    *,
    conversation=None,
    policy_history=None,
    allow_explicit_item: bool = False,
):
    check_text(body.model_dump(exclude_none=True))
    try:
        if body.topic == "policy":
            return await policy_result(body, request, subject, service, history=policy_history)
        await authorize_procurement(service, subject)
        if conversation is not None:
            return await conversation_result(
                body,
                request,
                subject,
                service,
                allow_explicit_item=allow_explicit_item,
                **conversation,
            )
        if body.topic == "reusable_license":
            return await inventory_result(body, subject, service)
        return price_result(
            body, await read_catalog(request, subject), allow_explicit_item=allow_explicit_item
        )
    except ApprovalError as exc:
        if exc.status == 403:
            return result(body.topic, "denied")
        if exc.status == 503:
            return result(body.topic, "unavailable")
        raise
    except (httpx.TransportError, psycopg.Error):
        return result(body.topic, "unavailable")


async def blocked_procurement_policy_inquiry(request, subject, service) -> dict:
    """Read the same authorized policy regardless of the rejected recipient or proposed edits."""
    return await inquiry_result(
        Inquiry(topic="policy", text=BLOCKED_PROCUREMENT_POLICY_QUERY), request, subject, service
    )


@router.post("/inquiries")
async def inquire(body: Inquiry, request: Request, subject: SubjectDep, service: ApprovalDep):
    return await inquiry_result(body, request, subject, service)


def display_price(cents: int, currency: str) -> str:
    units, remainder = divmod(cents, 100)
    return f"{units:,}.{remainder:02d} {currency}"


async def conversation_result(
    body,
    request,
    subject,
    service,
    *,
    state,
    inquiry_context,
    previous_text,
    allow_explicit_item: bool = False,
):
    text = normalize(body.text)
    stock = body.topic == "reusable_license"
    skus = list(dict.fromkeys(match[0].lower() for match in SKU.finditer(text)))
    prior, selected = recent_items(inquiry_context, None, [])
    referenced = referenced_items(text, prior, selected)
    catalog = []
    if not stock or (not skus and not (referenced and REFERENCE.search(text))):
        catalog = await read_catalog(request, subject)
    if not prior and previous_text:
        prior, selected = recent_items(None, previous_text, catalog)
        referenced = referenced_items(text, prior, selected)
    explicit = skus if stock and skus else [i.item_id for i in catalog_matches(text, catalog)]
    is_reference = bool(REFERENCE.search(text) or BARE_QUANTITY.fullmatch(text))
    if (
        not explicit
        and not (allow_explicit_item and body.item_id)
        and (
            (OTHER_ITEM.search(text) and not referenced)
            or (prior and is_reference and len(referenced) != 1 and not ALL_ITEMS.search(text))
        )
    ):
        return result(body.topic, "incomplete", clarify_product=True)
    if stock:
        ids = explicit or referenced or ([body.item_id] if body.item_id else [])
        if len(ids) > 5:
            return result(body.topic, "incomplete", clarify_product=True)
        answer = await scoped_inventory(body, subject, service, ids)
    else:
        total = bool(TOTAL.search(text))
        if len(referenced) == 1 and not explicit and not total and not allow_explicit_item:
            body = body.model_copy(update={"item_id": referenced[0]})
        answer = price_result(
            body,
            catalog,
            default_quantity=(state.get("quantity") or 1) if total else 1,
            order_lines=state.get("lines") if total else None,
            allow_explicit_item=allow_explicit_item,
        )
        if answer["status"] != "found":
            return answer
        ids = [entry["item"]["item_id"] for entry in answer.get("items", [answer])]
        if not explicit and BROWSE.search(text):
            ids = []
    if answer["status"] == "found":
        answer["inquiry_context"] = next_context(body.topic, prior, ids)
    return answer


def conversation_reply(answer, normalized):
    topic = answer["topic"]
    match answer["status"]:
        case "denied":
            return (
                "当前身份没有采购制度查询权限。"
                if topic == "policy"
                else "当前身份没有采购查询权限。"
            )
        case "unavailable":
            return (
                "采购制度暂时无法核实，请稍后重试。"
                if topic == "policy"
                else "采购信息暂时无法核实，请稍后重试。"
            )
        case "incomplete":
            if topic == "policy":
                return "请明确要查询的采购制度问题。"
            if answer.get("clarify_product"):
                return "请明确要查询哪款商品，可直接说商品名或编号。"
            return (
                "暂不能确认可复用席位。"
                if topic == "reusable_license"
                else ("请明确要查询的商品和席位数量（1 至 1,000 席）。")
            )
        case "empty":
            if topic == "policy":
                return "未查到相关采购制度条款。"
            return (
                "当前可见范围内没有可复用席位。"
                if topic == "reusable_license"
                else "未查到匹配的目录商品，请明确商品名称。"
            )
    if topic == "policy":
        excerpts = []
        for row in answer.get("items") or []:
            citation = row.get("citation") or ""
            quote = (row.get("quote") or "").strip()
            excerpts.append(f"{citation}：{quote}" if citation else quote)
        summary = "；".join(item for item in excerpts if item)
        threshold = answer.get("approval_threshold")
        if threshold and isinstance(threshold.get("threshold_cents"), int):
            amount = display_price(threshold["threshold_cents"], "CNY")
            prefix = f"当前采购高额审批阈值为 {amount}。"
            return f"{prefix}{summary}" if summary else prefix
        return summary or "未查到相关采购制度条款。"
    if topic == "reusable_license":
        details = "；".join(
            f"{row['item_id']}：可复用 {row['available']} 席" for row in answer["items"]
        )
        if not any(row["available"] for row in answer["items"]):
            details += "。当前可见范围内没有可复用席位。"
        return details
    prices = answer.get("items", [answer])
    details = []
    for row in prices:
        currency = row["currency"]
        unit = display_price(row["unit_price_cents"], currency)
        estimate = display_price(row["estimate_cents"], currency)
        details.append(
            f"{row['item']['name']}：目录单价 {unit}，{row['quantity']:,} 席估算 {estimate}"
        )
    if TOTAL.search(normalized) and len(prices) > 1 and not BROWSE.search(normalized):
        currencies = {row["currency"] for row in prices}
        if len(currencies) == 1:
            amount = sum(row["estimate_cents"] for row in prices)
            details.append(f"目录价合计 {display_price(amount, currencies.pop())}")
        else:
            details.append("商品币种不同，未合并金额")
    return "；".join(details) + "。按目录价估算，不作为正式报价。"


async def conversation_inquiry_turn(
    request,
    bound_approval_service,
    subject,
    text,
    state,
    *,
    inquiry_context=None,
    previous_text=None,
    explicit_topic: Topic | None = None,
    explicit_item_id: str | None = None,
) -> tuple[str | None, dict | None]:
    """Return an authorized reply and a bounded context for the next turn."""
    policy_history = bounded_policy_history(previous_text, inquiry_context)
    topic = explicit_topic or inquiry_topic(
        text, state, inquiry_context=inquiry_context, previous_text=previous_text
    )
    previous_text = bounded_previous(previous_text, state)
    if topic is None:
        return None, None
    # Bind each read to the product in its own question. Never split a change into reads.
    reads = [(topic, text)]
    if (
        explicit_topic is None
        and topic == "reusable_license"
        and (PRICE.search(text) or TOTAL.search(text))
    ):
        parts = [
            part.strip()
            for part in re.split(r"[?？。；;，]|(?<!\d),|,(?!\d)", text)
            if part.strip()
        ]
        classified = [(inquiry_topic(part, state), part) for part in parts]
        if len(classified) == 2 and {kind for kind, _ in classified} == {
            "directory_price",
            "reusable_license",
        }:
            reads = classified
    replies = []
    context = inquiry_context
    for kind, question in reads:
        target_item_id = explicit_item_id if explicit_item_id is not None else state.get("item_id")
        answer = await inquiry_result(
            Inquiry(topic=kind, text=question, item_id=target_item_id),
            request,
            subject,
            bound_approval_service,
            conversation=dict(state=state, inquiry_context=context, previous_text=previous_text),
            policy_history=policy_history if kind == "policy" else None,
            allow_explicit_item=explicit_item_id is not None,
        )
        replies.append(conversation_reply(answer, normalize(question)))
        if answer["status"] in {"denied", "unavailable"}:
            return "\n".join(replies), None
        if kind == "policy":
            context = {"topic": "policy"} if answer["status"] == "found" else None
        else:
            context = answer.get("inquiry_context") or (
                context if (context or {}).get("topic") != "policy" else None
            )
        previous_text = question
    return "\n".join(replies), context


async def conversation_inquiry(
    request,
    bound_approval_service,
    subject,
    text,
    state,
    *,
    inquiry_context=None,
    previous_text=None,
) -> str | None:
    reply, _ = await conversation_inquiry_turn(
        request,
        bound_approval_service,
        subject,
        text,
        state,
        inquiry_context=inquiry_context,
        previous_text=previous_text,
    )
    return reply
