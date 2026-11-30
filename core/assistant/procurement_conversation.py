"""Answers from the current conversation and authorized reads, before model investigation."""

import re
from contextlib import aclosing

import httpx
from fastapi import HTTPException

from core.errors import ApprovalError


def demand_lines(state):
    return (
        state.get("lines")
        or (state.get("draft") or {}).get("lines")
        or ([state] if state.get("item_id") else [])
    )


def draft_summary(state, directory=None):
    parts = []
    names = {
        row["id"]: row["display_name"]
        for row in (directory or {}).get("items", [])
        if row.get("display_name") and row["display_name"] != row["id"]
    }
    for line in demand_lines(state):
        quantity = line.get("quantity")
        people = "、".join(
            f"{names[pid]}（{pid}）" if pid in names else pid
            for pid in line.get("assignee_ids") or []
        )
        detail = f"{quantity} 席" if quantity else "数量待定"
        parts.append(
            f"{line.get('item_id') or '待选商品'} {detail}" + (f"（给 {people}）" if people else "")
        )
    purpose = state.get("purpose") or (state.get("draft") or {}).get("purpose")
    if purpose:
        parts.append(f"用途：{purpose}")
    if state.get("budget_cents") is not None:
        parts.append(f"新增费用上限 ¥{state['budget_cents'] / 100:,.2f}")
    return "；".join(parts)


def model_context(view):
    """A bounded description of employee input, not fresh supplier evidence."""
    state = view.get("requirement_state") or {}
    return {
        "lines": [
            {k: line[k] for k in ("item_id", "quantity", "assignee_ids") if k in line}
            for line in demand_lines(state)[:5]
        ],
        "purpose": state.get("purpose"),
        "budget_cents": state.get("budget_cents"),
        "last_question": state.get("ask") or state.get("pending_question"),
        "submitted": bool(view["submissions"]),
    }


READ_TOPICS = ("draft", "status", "next_step", "capabilities", "recipient_scope")
RECIPIENT_SCOPE_REPLY = (
    "名单中指定的使用人未能在当前采购目录唯一匹配，暂不能代办。本轮未更改采购需求。"
    "请核对人员编号，或请有相应权限的经办人办理。"
)

# Only an affirmative request scoped to the existing draft authorizes a supplier write.
# A named substitute product, hypothetical, negation or changed quantity must not match.
DRAFT_QUOTE = re.compile(
    r"(?:请|麻烦|我想|我要|我需要|我)?(?:你)?(?:先|只)?(?:帮我|给我|替我)?"
    r"(?:(?:为|对|按|就|针对|给)(?:当前|这份|这张|这个|现有|刚才的)?(?:草稿|采购草稿|整单|需求|清单))?"
    r"(?:向供应[商方])?(?:拿|取|获取|取得|索取|开|出|给|提供|要|申请|查|核实)(?:一下|一份|个|一个|一张|下)?"
    r"(?:当前草稿的|整单的)?(?:正式(?:的)?(?:供应[商方])?|供应[商方](?:当前|现在|这会儿)?(?:的)?(?:正式)?)报价(?:单)?"
)
NO_SUBMIT = re.compile(r"(?:请)?(?:先|暂时)?(?:别|不要|不用|不|勿)(?:提交|下单|付款|扣款)(?:申请)?")
QUOTE_DETAIL = re.compile(
    r"(?:看看|看下|我想知道|请告诉我|告诉我)?(?:实际多少(?:钱)?|合计多少(?:钱)?|"
    r"(?:能留|能保|有效)到(?:什么时[候间]|几[点时])|(?:报价)?有效期(?:多久|多长)?)"
)
QUOTE_CONTEXT = re.compile(
    r"(?:现在|目前)?草稿(?:上|里)?(?:写|填)的是(?:我|本人|我自己)\s*[一两二三四五六七八九十\d]+\s*席|"
    r"(?:[\d,.]+\s*[元块]|之前的价格|刚才的价格)(?:只是|是|算)?目录价(?:格)?(?:吧|吗)?|"
    r"没错|对的"
)


def requests_draft_quote(text):
    clauses = [c.strip() for c in re.findall(r"[^，,、。；;！？!?]+[？?]?", text) if c.strip()]
    return any(DRAFT_QUOTE.fullmatch(c) for c in clauses) and all(
        DRAFT_QUOTE.fullmatch(c)
        or NO_SUBMIT.fullmatch(c)
        or QUOTE_CONTEXT.fullmatch(c.rstrip("？?"))
        or QUOTE_DETAIL.fullmatch(c.rstrip("？?"))
        for c in clauses
    )


async def recipient_scope(service, subject):
    from apps.api.procurement import people

    directory = await people(subject, service)
    ids = [
        row["id"]
        for row in directory["items"]
        if row["department_id"] == directory["department_id"]
    ]
    if not ids:
        return "你的采购目录中没有可选使用人。请让有对应部门权限的经办人核对人员资料。"
    if ids == [subject.id]:
        return f"目前只能选你自己（{subject.id}）。给同事办理，请让有部门权限的经办人核对名单。"
    names = "、".join(ids[:10]) + ("等" if len(ids) > 10 else "")
    return f"你可以从当前采购人员目录中选择：{names}。未列入可选范围的人不能直接分配。"


def semantic_answer(topic, view):
    state = view.get("requirement_state", {})
    if reply := local_answer(topic, state, view):
        return reply
    if topic == "status":
        return "本会话已关联采购申请，请查看申请当前的审批和交付进度。"
    if topic == "capabilities":
        return (
            "我可以查商品、比目录价、核实可用许可、整理采购草稿和查进度。"
            "正式提交需要你核对办理单后确认。"
        )
    if topic == "next_step":
        if view["submissions"]:
            return "申请已提交，可以按原单查询审批和交付进度。"
        if view.get("current_revision"):
            return "办理单已生成，请核对商品、接收人和金额后确认。"
        return edit_answer({}, state) or "请告诉我要采购的商品和需要的数量。"
    raise ValueError("unsupported procurement read")


def question_kind(text):
    if re.search(
        r"(?:使用人|接收人|同事|名单).{0,32}(?:怎么选|能选谁|选不到|看不到|只看到)|(?:能否|能不能|可不可以|可以).{0,5}(?:分配给|给).{1,32}(?:吗|么|[？?]|$)",
        text,
    ):
        return "recipient_scope"
    if re.search(r"可以|能否|可不可以|能不能|[吗么][？?。]?$", text) and re.search(
        r"(?:再|另外|同时|顺便|追加).{0,18}(?:商品|一款|一种|一项|其他|别的)", text
    ):
        return "append_item"
    if re.search(
        r"提交(?:了[没吗么]|没有|了吗|了没有)|(?:是否|是不是|有没有|已经|到底).{0,8}提交|"
        r"(?:这[张笔个]?|目前|现在|当前).{0,12}(?:状态|进[度展]|到哪)|(?:申请|采购单).{0,6}到哪",
        text,
    ):
        return "status"
    if re.search(
        r"草稿.{0,18}(?:什么|有谁|哪些|是谁|给谁|看|几席|内容|现在)|"
        r"(?:看[一下看]*|列出|复述|核对).{0,6}(?:草稿|需求|清单|整单)|"
        r"(?:用途|使用人|接收人)(?:写的|填的|是|有).{0,3}[谁什么哪]",
        text,
    ):
        return "draft"
    return None


def local_answer(kind, state, view):
    if kind == "status" and not view["submissions"]:
        return "这张采购申请尚未提交。" + (
            "已生成办理单，等待你核对并确认。" if view.get("current_revision") else ""
        )
    if kind == "draft":
        summary = draft_summary(state)
        return f"当前采购需求：{summary}。" if summary else "当前还没有已填写的采购商品。"
    if kind == "append_item":
        return "可以同单追加，原商品会保留。要添加哪款商品？请说商品名或编号。"
    return None


def edit_answer(previous, state, directory=None):
    from core.assistant.procurement_dialogue import department_roster_issue

    if state.get("intent") == "withdrawn":
        return "采购办理已暂停。"
    if not state.get("intent") or previous == state:
        return None
    ask = state.get("ask") or state.get("pending_question")
    if isinstance(ask, dict) and ask.get("question"):
        return ask["question"]
    if ask == "item":
        return "这次需要采购哪款商品？"
    if ask == "assignees_unmatched":
        if issue := department_roster_issue(state):
            if issue == "unavailable" or directory is None:
                return "无法核实本部门的员工名单。请指明可选的使用人。尚未提交。"
            ids = directory.get("department_employee_ids") or []
            names = {p["id"]: p.get("display_name") or p["id"] for p in directory["items"]}
            options = "、".join(names[pid] for pid in ids[:10] if pid in names)
            target = next(
                (line for line in demand_lines(state) if line.get("department_roster_issue")), {}
            )
            ask_who = (
                "请问给哪一位？" if target.get("quantity") == 1 else "请指明使用人，或调整席位数。"
            )
            return (
                f"本部门可选的员工有{options}{'等' if len(ids) > 10 else ''}。"
                if options
                else "本部门没有可确定的普通员工。"
            ) + f"按当前人数和席位数无法确定名单。{ask_who}尚未提交。"
        return (
            "名单中有人未能在当前可见人员中唯一匹配，本轮没有替换这项商品的名单。请核对姓名或工号。"
        )
    lines = demand_lines(state)
    if not lines:
        return None
    summary = draft_summary(state, directory)
    if ask == "purpose":
        return f"已记下{summary}。这次采购的用途是什么？"
    for line in lines:
        if not line.get("quantity"):
            return f"{line['item_id']} 需要几席？"
        missing = line["quantity"] - len(line.get("assignee_ids") or [])
        if missing > 0 and not state.get("deferred_assignment"):
            return (
                f"已记下{summary}。{line['item_id']} 还有 {missing} 席要给谁用？"
                "名单未定也可以先留在草稿里。"
            )
    return f"当前采购需求：{summary}。尚未提交。"


async def authorized_catalog(request, subject):
    from apps.api.procurement import get_settings_dep, get_supplier_access

    from core.procurement import supplier

    async with aclosing(
        get_supplier_access(request, get_settings_dep(request), subject)
    ) as accesses:
        access = await anext(accesses)
        return [
            i.model_dump(mode="json")
            for i in await supplier.catalog(access.client, access.base_url, access.bearer)
        ]


async def process(service, subject, view, safe, conn):
    from apps.api.procurement import people, procurement_chat_directory
    from apps.api.procurement_inquiries import conversation_inquiry_turn, inquiry_topic

    from core.assistant import procurement_draft
    from core.assistant.procurement_dialogue import (
        apply_procurement_turn,
        department_roster_issue,
        has_department_roster_request,
        is_procurement_question,
        recipient_scope_blocked,
        revocation_kind,
    )
    from core.assistant.procurement_goal import (
        is_draft_request,
        requirement_ask,
        requirement_update,
    )

    prior = view.get("requirement_state", {})
    text = safe.get("selected_content", safe["content"])
    facts = safe["facts"]
    raw = facts.get("procurement_draft")
    bound = service.approvals.on_connection(conn)
    request = getattr(service.adapters, "http_request", None)
    if safe.get("business_clarification"):
        return prior, None, False
    if view["submissions"] and raw is None:
        return prior, "这张申请已经提交。请说明要查询的进度、要修订的商品，或明确说另开一单。", True
    if not facts and requests_draft_quote(text):
        if prior.get("intent") == "withdrawn":
            return prior, "采购已暂停，没有向供应商取价。要继续，请先明确恢复办理。", True
        if department_roster_issue(prior):
            return prior, "请先确定这项商品的使用人名单。本轮未取正式报价。", True
        if prior.get("ask"):
            return prior, prior["ask"]["question"] + "本轮未取正式报价。", True
        lines = demand_lines(prior)
        if not lines or not all(line.get("quantity") for line in lines):
            return prior, "要为哪款商品、几席取正式报价？本轮未取价。", True
        safe["requested_draft_quote"] = True
        return prior, None, True
    synthetic = raw is not None and text in {
        "保存采购草稿",
        "已明确采购使用人、商品与数量，准备新方案",
    }
    kind = None if facts else question_kind(text)
    last = (view["turns"] or [{}])[-1]
    references = {
        "inquiry_context": last.get("inquiry_context"),
        "previous_text": last.get("selected_content", last.get("content"))
        if not last.get("facts") and not last.get("business_clarification")
        else None,
    }
    topic = None if facts else inquiry_topic(text, prior, **references)

    async def inquire(state):
        answer, context = await conversation_inquiry_turn(
            request, bound, subject, text, state, **references
        )
        if context:
            safe["inquiry_context"] = context
        return answer

    # Mixed requests can revoke purchase authority and also ask for a read.
    scalar = dict(prior) if synthetic else requirement_update(text, prior, started=True)
    has_revocation = None if synthetic else revocation_kind(text)
    if (kind or topic) and not has_revocation:
        if kind == "recipient_scope":
            return prior, await recipient_scope(bound, subject), True
        answer = local_answer(kind, prior, view)
        if kind == "append_item" and prior.get("intent") in {"start", "conditional"}:
            from core.assistant.procurement_goal import FUZZY, QUANTITY, number

            quantities = [number(m[1]) for m in QUANTITY.finditer(text)]
            safe["append_item_question"] = {
                "quantity": quantities[0]
                if len(quantities) == 1 and 1 <= quantities[0] <= 10 and not FUZZY.search(text)
                else None
            }
        if not answer and topic and request is not None:
            answer = await inquire(prior)
        if answer:
            return prior, answer, True
        return prior, None, True
    item_id = facts.get("procurement_item_id")
    base = dict(prior)
    directory = None
    if isinstance(item_id, str):
        if base.get("item_id") and item_id != base["item_id"]:
            base.update(topup="none", topup_limit=None)
        base["item_id"] = item_id
    if synthetic:
        state = base
    elif scalar.get("intent") or base.get("intent") or has_revocation:
        group_request = has_department_roster_request(text)
        directory = await (procurement_chat_directory if group_request else people)(subject, bound)
        if has_revocation != "purchase" and recipient_scope_blocked(text, directory):
            safe["procurement_recipient_scope_blocked"] = True
            return prior, RECIPIENT_SCOPE_REPLY, True
        try:
            catalog = await authorized_catalog(request, subject) if request is not None else []
        except (httpx.HTTPError, TimeoutError, HTTPException, ApprovalError) as exc:
            status = getattr(exc, "status", getattr(exc, "status_code", 503))
            if status not in (502, 503, 504):
                raise
            if has_revocation:
                catalog = []
            else:
                return prior, "目录暂时无法核实，本轮未更改采购需求。请稍后再试。", True
        edit_text = text
        if last.get("append_item_question") and not facts:
            # Only an exact item answer accepts the offer to append; price questions do not.
            label = text.strip(" \t\r\n。！!").casefold()
            matches = [
                i
                for i in catalog
                if label
                in {
                    i["item_id"].casefold(),
                    i["name"].casefold(),
                    i["name"].removesuffix("席位").casefold(),
                }
            ]
            if len(matches) == 1 and matches[0]["item_id"] not in {
                line.get("item_id") for line in demand_lines(prior)
            }:
                qty = last["append_item_question"].get("quantity")
                edit_text = f"追加{str(qty) + '席' if qty else ''} {matches[0]['item_id']}"
        state = apply_procurement_turn(
            edit_text,
            base,
            catalog=catalog,
            directory=directory,
            subject_id=subject.id,
            started=True,
        )
        if group_request and state == prior:
            if prior.get("intent") == "withdrawn":
                return prior, "采购办理已暂停，名单没有更改。", True
            if len(demand_lines(prior)) > 1:
                return prior, "要为哪项商品指定使用人？请告诉我商品名或编号。原名单没有更改。", True
            if is_draft_request(text) and prior.get("intent"):
                return prior, "原草稿没有更改。要另外新建采购，请从新会话开始。", True
            if prior.get("intent"):
                return prior, edit_answer({}, prior, directory), True
    else:
        state = scalar
        if isinstance(item_id, str):
            state["item_id"] = item_id
    if (
        state.get("intent") == "conditional"
        and not requirement_ask(state)
        and (
            prior.get("intent") != "conditional"
            or prior.get("item_id") != state.get("item_id")
            or prior.get("quantity") != state.get("quantity")
            or prior.get("ask")
        )
    ):
        if request:
            state["item_id"] = await procurement_draft.resolve_condition_item(
                request, subject, text, state.get("item_id")
            )
        inventory = await procurement_draft.check_condition(bound, subject, state)
        if inventory["available"] < inventory["required"]:
            raise ApprovalError(409, "assistant_procurement_condition_not_met")
    if raw is not None:
        draft = procurement_draft.save(state, raw)
        if view["submissions"] and draft.get("revision_of") not in {
            sub["request_ref"]["id"]
            for sub in view["submissions"]
            if sub["request_ref"]["kind"] == "approval"
        }:
            raise ApprovalError(409, "assistant_submitted_procurement_requires_successor")
        procurement_draft.sync_saved_lines(state, draft)
        state["draft"] = draft
        state["purpose"] = draft["purpose"]
        if len(draft["lines"]) == 1:
            line = draft["lines"][0]
            state["assignee_ids"] = line["assignee_ids"]
            if state.get("topup") in {"fixed", "fill"} or state.get("lines"):
                state["item_id"] = line["item_id"]
                state["quantity"] = line["quantity"]
    state["ask"] = requirement_ask(state)
    if topic and has_revocation and request is not None:
        reply = await inquire(state)
        if reply:
            prefix = (
                "采购办理已暂停。" if state.get("intent") == "withdrawn" else "已撤回补买授权。"
            )
            return state, prefix + reply, False
    if not facts and is_procurement_question(text) and not has_revocation and state == prior:
        return prior, None, True
    return state, None if raw is not None else edit_answer(prior, state, directory), False
