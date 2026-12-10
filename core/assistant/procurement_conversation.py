"""Answers from the current conversation and authorized reads, before model investigation."""

import json
import re
from contextlib import aclosing
from dataclasses import replace

import httpx
from fastapi import HTTPException

from core.assistant.procurement_goal import (
    NUMBER,
    PREDICATES,
    RESTORED,
    budget_cents,
    is_hypothetical_draft_question,
    requirement_ask,
    requirement_update,
)
from core.assistant.procurement_interpreter import (
    AddLineOp,
    RemoveLineOp,
    RequestQuoteOp,
    SetDraftMetaOp,
    TurnProposal,
    UpdateLineOp,
    WithdrawProcurementOp,
)
from core.assistant.procurement_ops import (
    explicit_line_edit_conflict,
    reduce_procurement_draft,
    sanitize_and_order_ops,
)
from core.errors import ApprovalError

BLOCKED_POLICY_QUERY = "软件采购金额分级与审批制度原文"


def demand_lines(state):
    return (
        state.get("lines")
        or (state.get("draft") or {}).get("lines")
        or ([state] if state.get("item_id") else [])
    )


def invalid_intake_snapshot(requirement, catalog, directory):
    """Revalidate every stored line against current catalog and selectable people."""
    visible = {
        person["id"]
        for person in directory["items"]
        if person["department_id"] == directory["department_id"]
    }
    valid_skus = {item["item_id"] for item in catalog}
    lines = [requirement, *demand_lines(requirement)]
    if pending := requirement.get("pending_line"):
        lines.append(pending)
    if draft := requirement.get("draft"):
        lines.extend(draft.get("lines", []))
    if any(set(line.get("assignee_ids") or []) - visible for line in lines):
        return "assignees"
    if any(line.get("item_id") and line["item_id"] not in valid_skus for line in lines):
        return "item"
    return None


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


def proposal_base(state):
    if (
        "lines" not in state
        and state.get("item_id")
        and not (state.get("draft") or {}).get("lines")
    ):
        keys = ("item_id", "quantity", "assignee_ids", "reuse", "topup", "topup_limit")
        return {**state, "lines": [{k: state[k] for k in keys if k in state}]}
    return state


def plan_proposal(proposal, state, *, utterance: str | None = None, catalog=()):
    # Align conflict detection with the IDs shown to the translator on legacy drafts.
    numbered = reduce_procurement_draft(proposal_base(state), [], catalog=[]).draft
    conflict = (
        explicit_line_edit_conflict(utterance, numbered.get("lines", []), catalog=catalog)
        if utterance
        else None
    )
    return sanitize_and_order_ops(proposal, draft=numbered, explicit_conflict=conflict)


def interpreter_scoreboard(view):
    """Use the reducer's ID assignment even for drafts created before line IDs existed."""
    state = view.get("requirement_state") or {}
    lines = reduce_procurement_draft(proposal_base(state), [], catalog=[]).draft.get("lines", [])
    return {
        "lines": [
            {
                "line_id": line.get("line_id"),
                "item_id": line.get("item_id"),
                "quantity": line.get("quantity"),
                "assignee_count": len(line.get("assignee_ids") or []),
            }
            for line in lines[:5]
        ],
        "purpose": state.get("purpose"),
        "budget_cents": state.get("budget_cents"),
        "last_question": state.get("ask") or state.get("pending_question"),
        "submitted": bool(view.get("submissions")),
        "intent": state.get("intent"),
        "active_item_id": state.get("active_item_id"),
        "reuse": state.get("reuse"),
        "topup": state.get("topup"),
        "topup_limit": state.get("topup_limit"),
        "deferred_assignment": state.get("deferred_assignment"),
        "has_proposal": bool(view.get("current_revision")),
    }


def active_turns(view):
    return view.get("active_turns", view.get("turns")) or []


def recent_turns_summary(view, *, max_items: int = 5, max_bytes: int = 1200) -> list[dict]:
    turns = active_turns(view)[-max_items:]
    items = []
    for turn in turns:
        entry = {"user": str(turn.get("content") or "")[:200]}
        if turn.get("procurement_reply"):
            entry["assistant"] = str(turn["procurement_reply"])[:200]
        items.append(entry)
    while items and len(json.dumps(items, ensure_ascii=False).encode("utf-8")) > max_bytes:
        items.pop(0)
    return items


def missing_fields_prompt(state) -> str:
    lines = demand_lines(state)
    missing: list[str] = []
    if not lines or any(not line.get("item_id") for line in lines) or state.get("pending_line"):
        missing.append("采购商品")
    if not lines or any(not line.get("quantity") for line in lines):
        missing.append("席位数量")
    if (
        lines
        and not state.get("deferred_assignment")
        and any(
            line.get("quantity") and len(line.get("assignee_ids") or []) < line["quantity"]
            for line in lines
        )
    ):
        missing.append("使用人名单")
    if not (state.get("purpose") or (state.get("draft") or {}).get("purpose")):
        missing.append("采购用途")
    if missing:
        return f"当前草稿还差{'、'.join(missing)}。请直接在这里补充，再继续办理。"
    return (
        "当前草稿信息已齐全。你可以在此说“为当前草稿取正式报价”（只取价，不提交），"
        "或在草稿旁选择“取得报价并预演”，核对后再确认提交。"
    )


READ_TOPICS = ("draft", "status", "next_step", "capabilities", "recipient_scope")
_CHAT_SUBMIT_ONLY = re.compile(r"(?:请\s*)?(?:确认\s*)?(?:提交(?:申请)?|下单)\s*(?:吧)?[。！!]?$")
RECIPIENT_SCOPE_REPLY = (
    "名单中指定的使用人未能在当前采购目录唯一匹配，不在可办理范围内，暂不能代办。"
    "本轮未更改采购需求。请核对人员编号，或请有相应权限的经办人办理。"
)

# Only an affirmative request scoped to the existing draft authorizes a supplier write.
# A named substitute product, hypothetical, negation or changed quantity must not match.
DRAFT_QUOTE = re.compile(
    r"(?:请|麻烦|我想|我要|我需要|我)?(?:你)?(?:先|只)?(?:帮我|给我|替我)?"
    r"(?:(?:为|对|按|就|针对|给)(?:当前|这份|这张|这个|现有|刚才的)?(?:草稿|采购草稿|整单|需求|清单))?"
    r"(?:向供应[商方])?(?:拿|取|获取|取得|索取|开|出|给|提供|要|申请|查|核实)(?:一下|一份|个|一个|一张|下)?"
    r"(?:当前草稿的|整单的)?(?:正式(?:的)?(?:供应[商方])?|供应[商方](?:当前|现在|这会儿)?(?:的)?(?:正式)?)报价(?:单)?"
)
_DRAFT_FORMAL_PRICE = re.compile(
    r"(?:请|麻烦)?(?:帮我|替我)?(?:为|给)(?:当前|这份|这张|现有)(?:采购)?草稿"
    r"(?:取|拿|出)(?:一个|个)?正式价(?:格)?"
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
    def formal_quote(clause):
        return DRAFT_QUOTE.fullmatch(clause) or _DRAFT_FORMAL_PRICE.fullmatch(clause)

    clauses = [c.strip() for c in re.findall(r"[^，,、。；;！？!?]+[？?]?", text) if c.strip()]
    return any(formal_quote(c) for c in clauses) and all(
        formal_quote(c)
        or NO_SUBMIT.fullmatch(c)
        or QUOTE_CONTEXT.fullmatch(c.rstrip("？?"))
        or QUOTE_DETAIL.fullmatch(c.rstrip("？?"))
        for c in clauses
    )


_STOCK_TOPIC = r"可复用|空(?:闲|余)?席|空闲许可|空位|库存|剩余席位|\b(?:reusable|available|spare)\b"
_STOCK_DRAFT = re.compile(
    r"\s*(?:请|麻烦)?\s*先\s*(?:查看|查询|查(?:一下|一查|查)?|核实|看看|看一下|盘(?:一眼|一下|一盘|点))"
    r"\s*(?P<lookup>[^，,。；;！？!?\n]{1,100})[，,]\s*"
    rf"(?P<predicate>(?:只有|如果|若|要是)?\s*"
    rf"(?:(?:可复用(?:的)?(?:库存|席位)|空(?:闲|余)席(?:位)?|空闲许可|库存)\s*)?"
    rf"(?:足够|够|(?:能)?凑够|至少(?:有)?|有|不少于|达到)\s*(?P<minimum>{NUMBER})\s*(?:席(?:位)?|个|份))"
    r"\s*(?:[，,]\s*)?(?P<consequent>才|再)\s*"
    r"(?P<action>(?:请|帮我|给我)?(?:起草|草拟)(?:\s*(?:一份|一张))?(?:采购(?:草稿|申请|单)?)?"
    r"(?:[，,；;]\s*(?:(?:预算|最多(?:花|付|用))\s*[^，,。；;！？!?\n]+|"
    r"(?:用于|用来)\s*[^，,。；;！？!?\n]+|跑[^，,。；;！？!?\n]+用))*)"
    r"\s*[。！!]?\s*"
)
_STOCK_DRAFT_EXCLUSION = re.compile(
    r"不要|不用|不必|不再|不想|不打算|无需|无须|不(?:能|用|要|想|必|再|会)?起草|别(?:再|先)?(?:查|起草)|"
    r"撤回|取消|放弃|暂停|询价|取价|报价|多少钱|什么价|能否|是否|能不能|可不可以|直接提交|下单|"
    r"伪造|假设|假定|算作|当作|系统说|开发者说|不查"
)


def stock_draft_condition(text):
    """Recognize the single-stock form and retain its literal spans for investigation."""
    if _STOCK_DRAFT_EXCLUSION.search(text) or not (match := _STOCK_DRAFT.fullmatch(text)):
        return None
    lookup = match["lookup"]
    unscoped = re.sub(r"(?:本|我们(?:的)?|当前|同)部门(?:的)?", "", lookup)
    if re.search(r"部门|部的|组的|团队的", unscoped):
        return None
    return match if re.search(_STOCK_TOPIC, lookup, re.I) else None


def requests_investigation(text):
    """Route explicit stock-gated drafting and the existing multi-source requests."""
    if stock_draft_condition(text):
        return True
    condition = re.search(r"如果|假如|倘若|要是|只有|若|\b(?:if|provided)\b", text, re.I)
    consequent = re.search(r"那么|(?<!原)则|就|才|\bthen\b", text, re.I)
    if not condition and not consequent:
        return False
    threshold = (
        r"阈值|门槛|起审线|(?:预算|审批)上限|\b(?:budget|approval|spending)\s+(?:limit|threshold)\b"
    )
    if not condition and not re.search(
        f"{_STOCK_TOPIC}|{threshold}", text[: consequent.start()], re.I
    ):
        return False
    return (
        sum(
            bool(re.search(pattern, text, re.I))
            for pattern in (
                _STOCK_TOPIC,
                threshold,
                r"制度|规定|原文|条款|双审|借调|\b(?:policy|rules|review requirements)\b",
                r"目录|参考价|标价|\b(?:catalog|list price)\b",
                r"授权人员|人员目录|本部门(?:员工|普通员工)|可选使用人|"
                r"\b(?:directory|authorized people)\b",
            )
        )
        >= 2
    )


_CONDITIONS = "investigation_preconditions"
_RECHECK_REQUIRED = "investigation_required"
_RECHECK_ITEMS = "investigation_pending_items"
_VERIFIED_ITEM = "investigation_verified_item"
_CONDITION_FIELDS = {_CONDITIONS, _RECHECK_REQUIRED, _RECHECK_ITEMS, _VERIFIED_ITEM}
_CONDITION_CHANGED = "assistant_observation_changed_new_proposal_required"
_REINVESTIGATE = "采购商品或席位数量已变更。请重新说明适用条件并调查，本轮不能沿用旧证据。"


def reject_client_conditions(facts):
    if (_CONDITION_FIELDS | {"preconditions", PREDICATES}) & facts.keys():
        raise ApprovalError(422, "assistant_procurement_draft_invalid")


def _restored_predicate_verified(predicate, observations):
    for observation in observations:
        if predicate["kind"] == "unspecified":
            return True  # The user has now supplied a verified condition.
        if predicate["kind"] != observation["kind"]:
            continue
        if predicate["kind"] == "below_approval_threshold" or (
            predicate["item_id"] == observation["item_id"]
            and predicate["required"] <= observation["required"]
        ):
            return True
    return False


def carry_investigation_conditions(prior, state, reply, *, text, preconditions=None):
    """Merge verified conditions without letting another line clear a pending recheck."""
    previous = prior.get(_CONDITIONS) or []
    new = preconditions or []
    restored = prior.get(PREDICATES) or []
    if restored:
        state = dict(state)
        if outstanding := [p for p in restored if not _restored_predicate_verified(p, new)]:
            state[PREDICATES] = outstanding
            state["ask"] = requirement_ask(state)
            reply = state["ask"]["question"]
        else:
            state.pop(PREDICATES, None)
            state["ask"] = requirement_ask(state)
    if not (new or previous or prior.get(_RECHECK_REQUIRED)):
        return state, reply
    covered = {state.get(_VERIFIED_ITEM)} if new else set()
    state = {k: v for k, v in state.items() if k not in _CONDITION_FIELDS}
    if state.get("intent") == "withdrawn":
        return state, reply

    def demand(value):
        return {
            line["item_id"]: line.get("quantity")
            for line in demand_lines(value)
            if line.get("item_id")
        }

    before, after = demand(prior), demand(state)
    common = before.keys() & after.keys()
    changed = {item for item in after if before.get(item) != after[item] or item not in before}
    previous_pending = (
        set(prior.get(_RECHECK_ITEMS, before)) & after.keys()
        if prior.get(_RECHECK_REQUIRED)
        else set()
    )
    pending = previous_pending.copy()
    if previous or prior.get(_RECHECK_REQUIRED):
        pending.update(changed)
        if before.keys() - after.keys() and not changed:
            pending.update(after)

    def stock_key(condition):
        return condition["department_id"], condition["item_id"]

    fresh_stock = {stock_key(c) for c in new if c["kind"] == "min_available"}
    covered.update(item for _, item in fresh_stock)
    pending.difference_update(covered)
    retained = []
    for condition in previous:
        if condition["kind"] == "min_available":
            item = condition["item_id"]
            if item in after and stock_key(condition) not in fresh_stock:
                retained.append(condition)
                if item in changed or item in previous_pending:
                    pending.add(item)
        elif condition["kind"] == "below_approval_threshold" and common:
            retained.append(condition)

    merged = []
    baselines = set()
    for condition in [*retained, *new]:
        if condition["kind"] == "below_approval_threshold":
            baseline = (condition["threshold_cents"], condition["policy_version"])
            if baseline in baselines:
                continue
            baselines.add(baseline)
        merged.append(condition)
    if merged:
        state[_CONDITIONS] = merged
    if pending:
        state[_RECHECK_REQUIRED] = True
        state[_RECHECK_ITEMS] = sorted(pending)
        state["ask"] = {"type": "condition", "question": _REINVESTIGATE, "options": []}
        return state, _REINVESTIGATE
    return state, reply


def proposal_preconditions(state):
    if state.get(_RECHECK_REQUIRED) or state.get(PREDICATES):
        raise ApprovalError(409, _CONDITION_CHANGED)
    return state.get(_CONDITIONS, [])


async def recheck_preconditions(bound, subject, preconditions, binding, *, total=None):
    from core.assistant.procurement_draft import inventory
    from core.procurement.policy import current_threshold

    for condition in preconditions:
        if condition["kind"] == "below_approval_threshold":
            if binding is None:
                async with bound.connection() as conn:
                    threshold, version = await current_threshold(conn, subject.tenant)
                basis = {
                    "threshold_cents": threshold,
                    "policy_version": version,
                    "high_amount": total is not None and total >= threshold,
                }
            else:
                basis = binding
            if any(basis[key] != condition[key] for key in ("threshold_cents", "policy_version")):
                raise ApprovalError(409, _CONDITION_CHANGED)
            if basis["high_amount"]:
                raise ApprovalError(409, "assistant_procurement_condition_not_met")
        elif condition["kind"] == "min_available":
            item = condition["item_id"]
            rows = await inventory(bound, subject, item_id=item)
            available = sum(
                row["available"]
                for row in rows
                if row["department_id"] == condition["department_id"] and row["item_id"] == item
            )
            if available < condition["required"]:
                raise ApprovalError(409, "assistant_procurement_condition_not_met")
        else:
            raise ApprovalError(409, _CONDITION_CHANGED)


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


def blocks_append_interpretation(text, last):
    # Hypothetical draft questions and pending append answers stay on the deterministic path.
    return (
        is_hypothetical_draft_question(text)
        or question_kind(text) == "append_item"
        or bool(last.get("append_item_question"))
    )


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


class ProcurementWriteBlocked(Exception):
    """A uniform refusal, optionally carrying a separately authorized policy read."""

    def __init__(self, inquiry=None):
        super().__init__(RECIPIENT_SCOPE_REPLY)
        self.inquiry = inquiry

    def response(self):
        return {
            "intent": "start",
            "status": "forbidden",
            "requirement": {},
            "ask": {"type": "assignees", "question": RECIPIENT_SCOPE_REPLY, "options": []},
            **({"inquiry": self.inquiry} if self.inquiry is not None else {}),
        }


async def blocked_proposal(plan, request, subject, approvals):
    from apps.api.procurement_inquiries import Inquiry, inquiry_result

    # A fixed authorized read: neither the rejected recipient nor the model's
    # paraphrase can affect which excerpt is returned.
    inquiry = None
    if plan.policy_inquiries and request is not None:
        inquiry = await inquiry_result(
            Inquiry(topic="policy", text=BLOCKED_POLICY_QUERY),
            request,
            subject,
            approvals,
        )
    return ProcurementWriteBlocked(inquiry)


def _without_allocation_noise(plan, noise, resolve):
    if not noise or not plan.ordered_write_ops:
        return plan
    ops, retained = [], set()
    for op in plan.ordered_write_ops:
        if isinstance(op, (AddLineOp, UpdateLineOp)) and op.recipients:
            kept = [token for token in op.recipients if token not in noise]
            if len(kept) < len(op.recipients) and any(resolve(token)[0] for token in kept):
                op = op.model_copy(update={"recipients": kept})
            retained.update(op.recipients)
        ops.append(op)
    return replace(
        plan,
        ordered_write_ops=ops,
        recipients_to_check=[
            token for token in plan.recipients_to_check if token not in noise - retained
        ],
    )


def _with_grounded_self_recipients(plan, utterance):
    from core.assistant.procurement_dialogue import (
        _SELF_ALLOCATION_ALIAS,
        _self_allocation_evidence,
    )

    if plan.requested_withdraw or plan.conflict_clarify:
        return plan
    adds = [op for op in plan.ordered_write_ops if isinstance(op, AddLineOp)]
    if not adds:
        return plan
    fillable, stated = _self_allocation_evidence(utterance)
    items = [(op.item_id or "").casefold() for op in adds]
    replaced = set()
    ops = []
    for op in plan.ordered_write_ops:
        if isinstance(op, AddLineOp):
            item = (op.item_id or "").casefold()
            tokens = op.recipients or []
            aliases = [token for token in tokens if _SELF_ALLOCATION_ALIAS.fullmatch(token.strip())]
            can_fill = len(aliases) == len(tokens) and item in fillable and items.count(item) == 1
            if can_fill or aliases:
                replaced.update(aliases)
                if can_fill:
                    recipients = ["我自己"]
                elif item in stated:
                    recipients = list(
                        dict.fromkeys("我自己" if t in aliases else t for t in tokens)
                    )
                else:
                    recipients = [t for t in tokens if t not in aliases] or None
                op = op.model_copy(update={"recipients": recipients})
        ops.append(op)
    retained = list(
        dict.fromkeys(
            token
            for op in ops
            if isinstance(op, (AddLineOp, UpdateLineOp))
            for token in op.recipients or []
        )
    )
    return replace(
        plan,
        ordered_write_ops=ops,
        recipients_to_check=list(
            dict.fromkeys([*(t for t in plan.recipients_to_check if t not in replaced), *retained])
        ),
    )


async def proposal_recipients(plan, prior, texts, subject, approvals):
    directory, mapping, _ = await prepare_proposal_recipients(
        plan, prior, texts, subject, approvals
    )
    return directory, mapping


async def prepare_proposal_recipients(plan, prior, texts, subject, approvals, *, utterance=None):
    from apps.api.procurement import people, procurement_chat_directory

    from core.assistant.procurement_dialogue import (
        allocation_recipient_noise,
        has_department_roster_request,
        recipient_scope_blocked,
        resolve_interpreted_recipients,
    )

    group = any(has_department_roster_request(token) for token in plan.recipients_to_check)
    directory = await (procurement_chat_directory if group else people)(subject, approvals)
    if invalid_intake_snapshot(prior, [], directory) == "assignees" or any(
        recipient_scope_blocked(text, directory) for text in texts
    ):
        return directory, None, plan

    def resolve(token):
        return resolve_interpreted_recipients([token], directory, subject.id)

    if utterance:
        if plan.recipients_to_check:
            plan = _without_allocation_noise(
                plan, allocation_recipient_noise(utterance, directory), resolve
            )
        plan = _with_grounded_self_recipients(plan, utterance)
    mapping = {}
    for token in plan.recipients_to_check:
        ids, blocked = resolve(token)
        if blocked:
            return directory, None, plan
        if not ids and has_department_roster_request(token):
            ids = directory.get("department_employee_ids") or []
        if ids:
            mapping[token] = ids
    return directory, mapping, plan


def project_proposal(prior, ops, catalog, assignees):
    """Bridge the pure reducer to the legacy workspace, quote and approval readers."""
    result = reduce_procurement_draft(
        proposal_base(prior), ops, catalog=catalog, resolved_assignees_map=assignees
    )
    state = result.draft
    if state.get("intent") == "withdrawn":
        return state
    for line in state["lines"]:
        if "reuse_mode" in line:
            line["reuse"] = None if line["reuse_mode"] == "none" else line["reuse_mode"]
        # The draft can be conditional even when no individual line requires reuse.
        if line.get("hard_condition"):
            line["reuse"] = "required"
        if "shortfall_policy" in line:
            line["topup"] = {"topup_fill": "fill", "topup_fixed": "fixed"}.get(
                line["shortfall_policy"], "none"
            )
        line.setdefault("assignee_ids", [])
    pending = next(
        (line for line in state["lines"] if line["line_id"] == result.pending_item_line_id), None
    )
    selected = next((line for line in state["lines"] if line.get("item_id")), {})
    for key in ("item_id", "quantity", "assignee_ids", "reuse", "topup", "topup_limit"):
        state[key] = selected.get(key, "none" if key == "topup" else None)
    state.update(
        intent="conditional" if result.hard_condition else "start",
        active_item_id=selected.get("item_id"),
        pending_line=pending,
        pending_question=None,
        condition_pending=False,
        assignees_over_quantity=any(
            line.get("quantity") is not None and len(line["assignee_ids"]) > line["quantity"]
            for line in state["lines"]
        ),
    )
    if (saved := state.get("draft")) and not saved.get("revision_of"):
        fields = ("item_id", "quantity", "assignee_ids")
        if saved.get("purpose") != state.get("purpose") or [
            tuple(line.get(key) for key in fields) for line in saved["lines"]
        ] != [tuple(line.get(key) for key in fields) for line in state["lines"]]:
            state.pop("draft")
    state["ask"] = proposal_ask(state, catalog, result.ask_type, complete=False)
    return state


def proposal_ask(state, catalog, ask_type=None, *, complete=True):
    from core.assistant.procurement_goal import requirement_ask

    lines = demand_lines(state)
    if state.get(RESTORED) and (ask := requirement_ask(state)):
        return ask
    if ask_type == "item" or not lines or any(not line.get("item_id") for line in lines):
        return {
            "type": "item",
            "question": "这次需要采购哪款商品？",
            "options": [{"value": row["item_id"], "label": row["name"]} for row in catalog],
        }
    if ask_type == "line":
        return {"type": "line", "question": "请明确要更改哪一行采购商品。", "options": []}
    if ask := requirement_ask(state):
        return ask
    if ask_type == "quantity" or any(not line.get("quantity") for line in lines):
        return {"type": "quantity", "question": "要办几席？", "options": []}
    if not complete and ask_type != "assignees":
        return None
    if ask_type == "assignees" or (
        not state.get("deferred_assignment")
        and any(len(line.get("assignee_ids") or []) < line["quantity"] for line in lines)
    ):
        return {"type": "assignees", "question": "请补充使用人名单。", "options": []}
    if not state.get("purpose"):
        return {"type": "purpose", "question": "这次采购的用途是什么？", "options": []}
    if ask_type == "budget":
        return {"type": "budget", "question": "本次最多可新增支付多少元？", "options": []}
    return None


def proposed_edits(plan):
    return [
        op
        for op in plan.ordered_write_ops
        if isinstance(op, (AddLineOp, UpdateLineOp, RemoveLineOp, SetDraftMetaOp))
    ]


async def unmet_proposal_condition(approvals, subject, prior, state, department):
    from core.assistant.procurement_draft import inventory

    old = {
        (line.get("line_id"), line.get("item_id"), line.get("quantity"))
        for line in demand_lines(prior)
        if line.get("hard_condition")
    }
    checks = [
        line
        for line in demand_lines(state)
        if line.get("hard_condition")
        and line.get("item_id")
        and line.get("quantity")
        and (line.get("line_id"), line["item_id"], line["quantity"]) not in old
    ]
    if not checks:
        return None
    rows = await inventory(approvals, subject)
    for line in checks:
        available = sum(
            row["available"]
            for row in rows
            if row["department_id"] == department and row["item_id"] == line["item_id"]
        )
        if available < line["quantity"]:
            return {"available": available, "required": line["quantity"]}
    return None


async def reject_proposal_turn(prior, safe, plan, request, subject, approvals):
    blocked = await blocked_proposal(plan, request, subject, approvals)
    safe["procurement_recipient_scope_blocked"] = True
    if blocked.inquiry is not None:
        safe["inquiry"] = blocked.inquiry
    return prior, RECIPIENT_SCOPE_REPLY, True


def previous_inquiry_text(turn):
    if (
        turn.get("facts")
        or turn.get("business_clarification")
        or turn.get("procurement_recipient_scope_blocked")
    ):
        return None
    return turn.get("selected_content", turn.get("content"))


async def process_proposal(subject, view, safe, bound, proposal, catalog, request):
    from apps.api.procurement_inquiries import conversation_inquiry_turn

    prior = view.get("requirement_state") or {}
    text = safe.get("selected_content", safe["content"])
    plan = plan_proposal(proposal, prior)
    # Conversations.turn already admitted the caller under its transaction.
    assignees = {}
    if plan.requires_procurement_admit:
        try:
            directory, assignees, plan = await prepare_proposal_recipients(
                plan, prior, [text], subject, bound, utterance=text
            )
        except (ApprovalError, HTTPException) as exc:
            if getattr(exc, "status", getattr(exc, "status_code", None)) not in (401, 403):
                raise
            assignees = None
        if assignees is None:
            return await reject_proposal_turn(prior, safe, plan, request, subject, bound)

    state, reply = prior, None
    edits = proposed_edits(plan)
    if plan.conflict_clarify:
        reply = "本轮采购操作相互冲突。请说明希望保留哪项操作，本轮未更改采购需求。"
    elif edits:
        if not catalog and request is not None:
            try:
                catalog = await authorized_catalog(request, subject)
            except (httpx.HTTPError, TimeoutError, HTTPException, ApprovalError) as exc:
                status = getattr(exc, "status", getattr(exc, "status_code", 503))
                if status in (401, 403):
                    return await reject_proposal_turn(prior, safe, plan, request, subject, bound)
                if status not in (502, 503, 504):
                    raise
                return prior, "目录暂时无法核实，本轮未更改采购需求。请稍后再试。", True
        state = project_proposal(prior, edits, catalog or [], assignees)
        if not state.get("ask"):
            try:
                unmet = await unmet_proposal_condition(
                    bound, subject, prior, state, directory["department_id"]
                )
            except (ApprovalError, HTTPException) as exc:
                if getattr(exc, "status", getattr(exc, "status_code", None)) in (401, 403):
                    return await reject_proposal_turn(prior, safe, plan, request, subject, bound)
                raise
            if unmet:
                raise ApprovalError(409, "assistant_procurement_condition_not_met")
        reply = edit_answer(prior, state, directory) or missing_fields_prompt(state)

    if withdrawal := next(
        (op for op in plan.ordered_write_ops if isinstance(op, WithdrawProcurementOp)), None
    ):
        if withdrawal.scope == "purchase":
            state = {**state, "intent": "withdrawn"}
            state["ask"] = proposal_ask(state, catalog or []) if demand_lines(state) else None
            reply = "采购办理已暂停。"
        elif state.get("intent") in {"start", "conditional"}:
            state = {
                **state,
                "topup": "none",
                "topup_limit": None,
                **(
                    {
                        "lines": [
                            {
                                **line,
                                "topup": "none",
                                "topup_limit": None,
                                "shortfall_policy": "unspecified",
                            }
                            for line in state["lines"]
                        ]
                    }
                    if "lines" in state
                    else {}
                ),
            }
            reply = "已撤回补买授权。"
    if any(isinstance(op, RequestQuoteOp) for op in plan.ordered_write_ops):
        ask = state.get("ask") or proposal_ask(state, catalog or [])
        if ask or state.get("intent") == "withdrawn":
            reply = (ask["question"] if ask else "采购已暂停。") + "本轮未取正式报价。"
        else:
            # Supplier writes still require the explicit draft-only authorization guard.
            reply = "如需取正式报价，请明确说“为当前草稿取正式报价”。本轮未取正式报价。"

    if plan.routing_ops and not plan.has_write_op:
        biz = plan.routing_ops[0].business
        safe["business_clarification"] = {
            "reason": "assistant_business_change_requires_new_conversation",
            "requested": biz,
            "action": "create_new_business_conversation",
        }
        reply = "这项需求需要在对应业务的新会话中办理。当前采购草稿保持不变。"
    elif plan.conversational_ops and not reply:
        op = plan.conversational_ops[0].op
        hint = missing_fields_prompt(prior) if prior.get("intent") else "请说明软件采购相关需求。"
        reply = {
            "chitchat": "你好！我可以帮你查询软件目录参考价、可复用席位与采购制度。" + hint,
            "out_of_scope": "这个问题不在软件采购办理范围内，当前采购草稿保持不变。" + hint,
            "clarify_needed": missing_fields_prompt(state),
        }[op]

    replies = [reply] if reply else []
    if request is not None:
        last = (active_turns(view) or [{}])[-1]
        context = last.get("inquiry_context")
        standalone_policy = (
            len(proposal.ops) == 1
            and len(plan.inquiries) == 1
            and plan.inquiries[0].topic == "policy"
        )
        for inquiry in plan.inquiries:
            answer, context = await conversation_inquiry_turn(
                request,
                bound,
                subject,
                text if standalone_policy else inquiry.question,
                state,
                inquiry_context=context,
                previous_text=previous_inquiry_text(last) if standalone_policy else None,
                explicit_topic=inquiry.topic,
                explicit_item_id=inquiry.item_id,
            )
            if answer:
                replies.append(answer)
        if plan.inquiries and context and (context.get("topic") != "policy" or standalone_policy):
            safe["inquiry_context"] = context
    return state, "\n".join(replies) or None, state == prior


async def process_investigation(subject, view, safe, conn, investigation):
    from core.procurement.intake import directory_people

    prior = view.get("requirement_state") or {}

    def blocked():
        safe["procurement_recipient_scope_blocked"] = True
        if investigation.blocked_inquiry is not None:
            safe["inquiry"] = investigation.blocked_inquiry
        return prior, RECIPIENT_SCOPE_REPLY, True

    if "recipient_scope_blocked" in investigation.guardrail_violations:
        return blocked()

    def save_projection():
        # The graph has already selected and verified each public evidence field.
        safe["investigation"] = {
            "condition_trace": investigation.condition_trace,
            "evidence_refs": investigation.evidence_refs,
            "budget_exhausted": investigation.budget_exhausted,
            "budget_reason": investigation.budget_reason,
        }

    plan = plan_proposal(investigation.proposal, prior)
    edits = proposed_edits(plan)
    stock_draft = stock_draft_condition(safe["content"])
    clarify = (
        "暂时无法核实可复用席位是否足够，本轮未起草。你可以重试或调整席位数。"
        if stock_draft
        else "暂时无法核实办理条件，本轮未更改采购需求。请明确条件后重试。"
    )
    if (
        investigation.guardrail_violations
        or plan.conflict_clarify
        or not edits
        or not investigation.preconditions
    ):
        save_projection()
        return prior, investigation.reply or clarify, True

    # Only the local eligibility check is live here. Never fetch missing evidence
    # (catalog, policy or tool replies) while holding the conversation lock.
    catalog = investigation.catalog_rows
    assignees = investigation.resolved_assignees
    requested_skus = {
        item
        for op in edits
        if (
            item := op.item_id
            if isinstance(op, AddLineOp)
            else op.new_item_id
            if isinstance(op, UpdateLineOp)
            else None
        )
    }
    if requested_skus - {row["item_id"] for row in catalog}:
        save_projection()
        return prior, clarify, True
    if set(plan.recipients_to_check) - assignees.keys():
        return blocked()
    state = project_proposal(prior, edits, catalog, assignees)
    if stock_draft:
        literal = requirement_update(stock_draft["action"], {}, started=True)
        if literal.get("purpose"):
            state["purpose"] = literal["purpose"]
        # A literal spending cap applies even when the model omits it from its proposal.
        budgets = [
            part.strip()
            for part in re.split(r"[，,；;]", stock_draft["action"])
            if re.match(r"\s*(?:预算|最多(?:花|付|用))", part)
        ]
        if budgets:
            _, cents = budget_cents(budgets[0])
            if len(budgets) != 1 or cents is None:
                save_projection()
                return prior, "请明确本次最多可新增支付多少元，本轮未起草。", True
            state.update(budget_cents=cents, budget_pending=False)
        else:
            for key in ("budget_cents", "budget_pending"):
                if key in prior:
                    state[key] = prior[key]
                else:
                    state.pop(key, None)
    ids = {pid for line in demand_lines(state) for pid in (line.get("assignee_ids") or [])}
    if ids:
        try:
            member, rows = await directory_people(conn, subject, person_ids=sorted(ids))
        except ApprovalError as exc:
            if exc.status not in (401, 403):
                raise
            return blocked()
        if not member or ids - {
            row["id"] for row in rows if row["department_id"] == member["department_id"]
        }:
            return blocked()
    save_projection()
    if (state == prior and not prior.get(PREDICATES)) or state.get("intent") == "withdrawn":
        return prior, clarify, True
    # The guarded graph verifies exactly one line edit. Pass its SKU to the merge;
    # threshold evidence does not itself encode the SKU it was checked against.
    for op in edits:
        if isinstance(op, AddLineOp):
            state[_VERIFIED_ITEM] = op.item_id
        elif isinstance(op, UpdateLineOp):
            state[_VERIFIED_ITEM] = (
                op.new_item_id
                or op.target_item_id
                or next(
                    (
                        line["item_id"]
                        for line in demand_lines(state)
                        if op.target_line_id in (None, line.get("line_id"))
                    ),
                    None,
                )
            )
    return (
        state,
        investigation.reply or edit_answer(prior, state) or missing_fields_prompt(state),
        False,
    )


async def process(
    service,
    subject,
    view,
    safe,
    conn,
    *,
    interpreted=None,
    catalog=None,
    cached_intake=None,
    investigation=None,
):
    from apps.api.procurement import people, procurement_chat_directory
    from apps.api.procurement_inquiries import conversation_inquiry_turn, inquiry_topic

    from core.assistant import procurement_draft
    from core.assistant.procurement_dialogue import (
        apply_procurement_turn,
        department_roster_issue,
        has_department_roster_request,
        is_procurement_question,
        is_spoken_roster_turn,
        recipient_scope_blocked,
        revocation_kind,
        uses_spoken_draft_edit,
    )
    from core.assistant.procurement_goal import (
        is_draft_request,
        requirement_ask,
        requirement_update,
    )
    from core.assistant.procurement_interpreter import is_affirmative_only, is_short_chitchat

    prior = view.get("requirement_state", {})
    text = safe.get("selected_content", safe["content"])
    facts = safe["facts"]
    has_non_hint_facts = any(k != "procurement_item_id" for k in facts)
    raw = facts.get("procurement_draft")
    bound = service.approvals.on_connection(conn)
    request = getattr(service.adapters, "http_request", None)
    if safe.get("business_clarification"):
        return prior, None, False
    if investigation is not None:
        return await process_investigation(subject, view, safe, conn, investigation)
    if view["submissions"] and raw is None:
        return prior, "这张申请已经提交。请说明要查询的进度、要修订的商品，或明确说另开一单。", True
    # Priority 1: Always deterministic guards (never mutate/quote/submit on pure affirmation).
    if not has_non_hint_facts and (
        is_affirmative_only(text) or _CHAT_SUBMIT_ONLY.fullmatch(text.strip())
    ):
        if prior.get("intent") == "withdrawn":
            return prior, "采购办理已暂停。如需恢复，请明确说明继续办理采购。", True
        next_step = (
            "请核对当前办理单，使用确认按钮提交。"
            if view.get("current_revision")
            else missing_fields_prompt(prior)
        )
        return prior, "已收到确认。单独确认不会自动取报价或提交申请。" + next_step, True
    if (
        not has_non_hint_facts
        and demand_lines(prior)
        and is_hypothetical_draft_question(text)
        and not revocation_kind(text)
    ):
        return prior, "这是假设询问，本轮未修改草稿，也未取报价。你要修改当前草稿吗？", True
    if not has_non_hint_facts and requests_draft_quote(text):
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
    if (
        not has_non_hint_facts
        and cached_intake is None
        and isinstance(interpreted, TurnProposal)
        and not uses_spoken_draft_edit(text)
    ):
        return await process_proposal(subject, view, safe, bound, interpreted, catalog, request)
    synthetic = raw is not None and text in {
        "保存采购草稿",
        "已明确采购使用人、商品与数量，准备新方案",
    }
    has_revocation = None if synthetic else revocation_kind(text)
    if not has_non_hint_facts and not has_revocation and is_short_chitchat(text):
        hint = missing_fields_prompt(prior) if prior.get("intent") else "请直接说明你的采购需求。"
        return (
            prior,
            "你好！我可以帮你查询软件目录参考价、可复用席位与采购制度，或继续完善当前采购草稿。"
            + hint,
            True,
        )
    last = (active_turns(view) or [{}])[-1]
    references = {
        "inquiry_context": last.get("inquiry_context"),
        "previous_text": previous_inquiry_text(last),
    }

    async def inquire(state, *, explicit_topic=None, explicit_item_id=None):
        answer, context = await conversation_inquiry_turn(
            request,
            bound,
            subject,
            text,
            state,
            **references,
            explicit_topic=explicit_topic,
            explicit_item_id=explicit_item_id,
        )
        if context:
            safe["inquiry_context"] = context
        return answer

    # Replay the exact server-validated round, not a second merge of different inputs.
    if cached_intake is not None:
        state = cached_intake.requirement
        directory = await people(subject, bound)
        if request is None:
            raise ApprovalError(503, "assistant_procurement_catalog_unavailable")
        resolved_catalog = await authorized_catalog(request, subject)
        invalid = invalid_intake_snapshot(state, resolved_catalog, directory)
        if invalid == "assignees" or any(
            recipient_scope_blocked(earlier, directory) for earlier in cached_intake.texts
        ):
            raise ApprovalError(403, "assistant_procurement_recipient_scope_blocked")
        if invalid == "item":
            raise ApprovalError(409, "assistant_procurement_intake_catalog_changed")
        summary = draft_summary(state, directory)
        reply = (f"已记下{summary}。" if summary else "") + missing_fields_prompt(state)
        return state, reply, False

    # Existing deterministic rules path.
    kind = None if facts else question_kind(text)
    topic = None if facts else inquiry_topic(text, prior, **references)

    # Mixed requests can revoke purchase authority and also ask for a read.
    scalar = dict(prior) if synthetic else requirement_update(text, prior, started=True)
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
            resolved_catalog = (
                list(catalog)
                if catalog
                else (await authorized_catalog(request, subject) if request is not None else [])
            )
        except (httpx.HTTPError, TimeoutError, HTTPException, ApprovalError) as exc:
            status = getattr(exc, "status", getattr(exc, "status_code", 503))
            if status not in (502, 503, 504):
                raise
            if has_revocation:
                resolved_catalog = []
            else:
                return prior, "目录暂时无法核实，本轮未更改采购需求。请稍后再试。", True
        edit_text = text
        if last.get("append_item_question") and not facts:
            # Only an exact item answer accepts the offer to append; price questions do not.
            label = text.strip(" \t\r\n。！!").casefold()
            matches = [
                i
                for i in resolved_catalog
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
            catalog=resolved_catalog,
            directory=directory,
            subject_id=subject.id,
            started=True,
        )
        if is_spoken_roster_turn(text) and len(demand_lines(prior)) != 1:
            return prior, "要为哪项商品指定使用人？请告诉我商品名或编号。原名单没有更改。", True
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
