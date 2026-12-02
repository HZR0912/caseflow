"""Literal user spans plus current authorized evidence, never model-authored IDs or money."""

import re
from decimal import Decimal

from core.assistant.evidence import person_resolved
from core.errors import ApprovalError

NUMBERS = dict(zip("一两二三四五六七八九十", (1, 2, 2, 3, 4, 5, 6, 7, 8, 9, 10), strict=True))
NUMBER = r"[0-9]+|[一两二三四五六七八九十]"
UNITS = r"[位名个席套份]"
QUANTITY = re.compile(rf"(?<![0-9.])({NUMBER})\s*{UNITS}(?![左右上下])")
FUZZY = re.compile(
    rf"[一两二三四五六七八九十]\s*[一两二三四五六七八九十]\s*{UNITS}"
    rf"|(?:{NUMBER})\s*(?:到|至|～|~|—|-|、|/|或)\s*(?:{NUMBER})\s*{UNITS}"
    r"|(?:几个|几席|几份|几套|多少席|若干|大概|大约|左右|上下|[一两二三四五六七八九十]来[个席套份])"
    rf"|(?:{NUMBER})\.[0-9]+\s*{UNITS}|(?:{NUMBER})\s*(?:箱|打)"
    rf"|(?:[-−]\s*|负\s*)(?:{NUMBER})\s*{UNITS}"
)
START = re.compile(
    r"开始办理采购|申请采购|采购申请|(?:给|为|替)[^，。；！？]{1,20}(?:办|买|采购)|"
    r"(?:帮我|替我|请|我要|我想)(?:办理|买|订购|申请|采购)|"
    r"(?:买|订购|购买|新购|采购|办理?)\s*[0-9一两二三四五六七八九十几若干]"
)
NAMED_PURCHASE_APPLICATION = re.compile(
    r"(?:^|[，。；,;！!])\s*(?:(?:请|麻烦|帮我|我要|我想|先|就)\s*)*"
    r"(?:给|为|替)\s*[^，。；！？,;!?]{1,100}?\s*申请(?:采购)?\s*"
    rf"(?:{NUMBER})\s*席(?![^，。；！？,;!?]*[？?])"
)
_DRAFT_REQUEST = re.compile(
    r"^(?:那就\s*)?(?:请|帮我|替我|麻烦)\s*(?:帮我\s*)?(?:准备|拟)\s*"
    r"(?:一份\s*)?采购草稿\s*(?=[:：,，。；;！!]|$)"
)
_NEW_SEAT_REQUEST = re.compile(
    rf"^(?:请\s*)?(?:新建|创建)\s*`?[A-Za-z0-9_-]+-seat`?\s*(?:{NUMBER})\s*席"
    r"(?=\s*(?:[，,。；;！!]|$))",
    re.IGNORECASE,
)
_SEAT_ACTION = re.compile(
    r"^(?:(?:请|麻烦|帮我|先|想|我想)\s*)*(?:(?:给|为|替)[^，。；！？,;!?]{1,40}?)?"
    rf"(?:准备|申请|保存|办)\s*(?:{NUMBER})\s*席(?:位)?\s*"
    r"[a-z0-9_-]+-seat(?=\s*(?:[，。；！,;!]|$))",
    re.IGNORECASE,
)
_STOCK = r"(?:可复用(?:的)?(?:许可|席位)?|空(?:闲|余)?席(?:位)?|空闲许可|库存|现有许可)"
_CONDITION_ACTION = (
    r"(?:给我\s*)?(?:办理?|申请|采购|开始办理|继续办理|使用|用)"
    rf"(?=$|[，。；！？,;!?\s]|{NUMBER}|这|它|现有许可)"
)
CONDITIONAL = re.compile(
    rf"(?:如果|要是|只有|除非)\s*[^，。；！？,;!?]{{0,24}}?{_STOCK}"
    rf"[^，。；！？,;!?]{{0,12}}?[，,]?\s*(?:才|就|再)\s*{_CONDITION_ACTION}|"
    rf"(?:有(?:足够(?:的)?)?\s*{_STOCK}|{_STOCK}\s*(?:足够|够|充足))"
    rf"\s*[，,]?\s*(?:才|就|再)\s*{_CONDITION_ACTION}"
)
OTHER_CONDITION = re.compile(
    rf"(?:如果|要是|只有|除非)[^。；！？;!?]{{1,60}}?(?:才|再|就)\s*{_CONDITION_ACTION}"
)
NO_NEW_PURCHASE = re.compile(
    r"(?:^|[\s，。；！,;!])(?:只用(?:现有|已有|可复用)|只复用|仅复用|不新购|不购买新许可|不要新购)"
    r"(?=$|[\s，。；！,;!])"
)
INQUIRY = re.compile(
    r"多少钱|什么价|怎么(?:买|办|采购)|如何|能否|有没有|有无|是否|采购制度|采购说明|"
    r"(?:吗|么)[？?]?$|先问|查一下|了解|估算|报价"
)
NEGATED = re.compile(
    r"(?:暂不|先不|不用|不要|不必|不想|不打算|不再|不考虑|不是|并非|无需|无须|别|不)"
    r"(?:再|先|直接|同意|允许|已经|需要|考虑|用|要|想|必|给|替|帮|为|我|您|你|\s){0,12}"
    r"(?:提交|办理?|采购|购买|订购|新购|补买|补购|买)"
)
TOPUP = re.compile(
    rf"(?:同意|允许|可以|只|最多|就)?\s*(?:补买|补购|买差额)\s*"
    rf"(?:最多|至多|不超过|不超)?\s*({NUMBER})\s*{UNITS}"
)
_TOPUP_BOUND = re.compile(
    r"(?:最多|至多|不超过|不超)\s*(?:补买|补购)|(?:补买|补购)\s*(?:最多|至多|不超过|不超)"
)
FILL = re.compile(
    r"(?:不足|不够|缺口|差额)[^，。；！？]{0,8}(?:补买|补购|新购|买)|"
    r"(?:补买|补购|新购|买)[^，。；！？]{0,6}(?:差额|缺口)"
)
_BUDGET_WORDS = r"上限|最高|最多|不能超过|不超过|不超|是|为|[:：=]"
_BUDGET_EDIT = r"改[成为到]|调整[为到]|更正[为到]"
MONEY = re.compile(
    r"(?<![0-9.\-−])(?:人民币|[¥￥])?\s*"
    r"([0-9]+(?:\.[0-9]{1,2})?|[零一两二三四五六七八九十百千万]+)"
    r"\s*(万|千|百)?\s*(?:元|块(?:钱)?|人民币)"
)
# An isolated "最多 50 元" is a cap; "最多 2 席" and an original-price remark are not.
BUDGET = re.compile(
    rf"预算|最多(?:花|付|用)|不能超过|不超过|不超|上限|"
    rf"(?<![^，。；！？,;!?\n])\s*最多(?=\s*{MONEY.pattern})"
)
SELF_NAMES = ("我自己", "我本人", "本人", "我")
SELF_RECIPIENT = re.compile(
    r"(?:给|为|替)我(?:自己|本人)?(?:用|使用)|我自己用|"
    rf"(?:其中\s*)?({NUMBER})\s*[席套份]\s*(?:分配)?给我(?:自己|本人)?(?=\s*[,，。；;！!？?]|\s*$)"
)


def number(raw):
    return int(raw) if raw.isascii() and raw.isdigit() else NUMBERS[raw]


def is_draft_request(text: str) -> bool:
    """Recognize a direct request to prepare a draft, not a question about it."""
    return bool(
        _DRAFT_REQUEST.match(text.strip()) or _NEW_SEAT_REQUEST.match(text.strip())
    ) and not ("？" in text or "?" in text or INQUIRY.search(text))


def budget_cents(text):
    marker = BUDGET.search(text)
    if not marker:
        return False, None
    fragment = re.split(r"[，。；！？,;!?]", text[marker.end() :], maxsplit=1)[0].strip()
    fragment = re.sub(rf"^(?:(?:{_BUDGET_WORDS})\s*)+", "", fragment)
    if re.match(r"(?:不是|并非|不要|不用|不变|不(?:再)?(?:改|调整|变更|提高|降低))", fragment):
        return False, None
    if correction := re.search(_BUDGET_EDIT, fragment):
        former = re.sub(r"^(?:从|由)\s*", "", fragment[: correction.start()].strip())
        if former and not MONEY.fullmatch(former):
            return True, None
        fragment = fragment[correction.end() :].strip()
    amount = MONEY.fullmatch(fragment)
    if not amount:
        return True, None
    raw, scale = amount.groups()
    if raw.isascii():
        value = Decimal(raw)
    else:
        if re.search(r"[百千万][一两二三四五六七八九]$", raw):
            return True, None
        units = {"十": 10, "百": 100, "千": 1000, "万": 10000}
        value = group = digit = 0
        for char in raw:
            if char == "万":
                value += (group + digit or 1) * 10000
                group = digit = 0
            elif char in units:
                group += (digit or 1) * units[char]
                digit = 0
            else:
                digit = NUMBERS.get(char, 0)
        value += group + digit
    cents = int(value * {None: 1, "百": 100, "千": 1000, "万": 10000}[scale] * 100)
    return True, cents if cents <= 10**12 else None


def requirement_update(text, previous=None, *, started=False):
    """Derive user authorization from the current turn, never from a model or draft JSON."""
    text = text.strip()
    old = previous or {}
    state = dict(old)
    clauses = re.split(r"[，。；！？,;!?]", text)
    affirmative = "，".join(clause for clause in clauses if not NEGATED.search(clause))
    conditional = bool(CONDITIONAL.search(affirmative))
    reuse_only = bool(NO_NEW_PURCHASE.search(text)) and not bool(INQUIRY.search(text))
    unsupported = bool(OTHER_CONDITION.search(text)) and not conditional
    topup = TOPUP.search(affirmative)
    fill = FILL.search(affirmative)
    inquiry = bool(INQUIRY.search(text))
    denied_topup = any(
        NEGATED.search(clause) and re.search(r"补买|补购|新购|不够|缺口", clause)
        for clause in clauses
    )
    explicit = (
        conditional
        or is_draft_request(text)
        or (
            not inquiry
            and bool(
                START.search(affirmative)
                or NAMED_PURCHASE_APPLICATION.search(text)
                or _SEAT_ACTION.match(affirmative)
            )
        )
    )
    if explicit and (conditional or not old.get("intent")):
        state["intent"] = "conditional" if conditional or unsupported else "start"
    if not (started or explicit or old):
        return {}
    if inquiry and not conditional:
        return state
    if conditional or unsupported or reuse_only:
        state.update(
            condition_pending=unsupported, reuse="required", topup="none", topup_limit=None
        )
    elif re.search(r"优先.{0,4}复用|先复用|先用(?:现有|已有|空闲)许可", text):
        state.update(reuse=state.get("reuse") or "preferred", topup="none", topup_limit=None)
    if re.search(r"只(?:用|复用)|仅(?:用|复用)", text):
        state.update(reuse="required", topup="none", topup_limit=None)
    elif denied_topup:
        state.update(reuse=state.get("reuse") or "preferred", topup="none", topup_limit=None)
    elif topup and state.get("reuse") != "required":
        state.update(reuse="preferred", topup="fixed", topup_limit=number(topup[1]))
    elif _TOPUP_BOUND.search(affirmative):
        state.update(reuse=state.get("reuse") or "preferred", topup="none", topup_limit=None)
    elif fill and state.get("reuse") != "required":
        state.update(reuse="preferred", topup="fill", topup_limit=None)
    has_budget, cents = budget_cents(text)
    if has_budget:
        state.update(budget_cents=cents, budget_pending=cents is None)
    # Top-up amounts and money amounts do not replace the requested total.
    self_seat = SELF_RECIPIENT.search(affirmative)
    quantity_text = TOPUP.sub("", MONEY.sub("", affirmative))
    if self_seat and self_seat[1] and "其中" in self_seat[0]:
        quantity_text = quantity_text.replace(self_seat[0], "", 1)
    quantities = {number(match[1]) for match in QUANTITY.finditer(quantity_text)}
    correction = re.search(
        rf"(?:改为|改成|调整为)\s*({NUMBER})\s*{UNITS}?(?=\s|[，。；！？]|$)", quantity_text
    )
    choice = re.fullmatch(rf"(?:选|就|要)?\s*({NUMBER})\s*{UNITS}?", quantity_text.strip())
    if FUZZY.search(quantity_text):
        state.update(quantity=None, quantity_pending=True)
    elif correction or (old.get("quantity_pending") and choice):
        selected = number((correction or choice)[1])
        certain = 1 <= selected <= 10
        state.update(quantity=selected if certain else None, quantity_pending=not certain)
    elif quantities:
        selected = next(iter(quantities))
        certain = len(quantities) == 1 and 1 <= selected <= 10
        state.update(quantity=selected if certain else None, quantity_pending=not certain)
    if (
        not (topup or fill)
        and old.get("quantity") is not None
        and (old["quantity"] != state.get("quantity"))
    ):
        state.update(topup="none", topup_limit=None)
    if self_seat and (not self_seat[1] or number(self_seat[1]) == 1):
        state["self_reference"] = True
    if re.search(r"先买后分配|先买.{0,25}(?:后|再)(?:分配|指定)", text) or (
        re.search(r"(?:现在|先|立即)(?:购买|采购|买)", text)
        and re.search(r"(?:人员|接收人|使用人).{0,8}(?:下周|稍后|之后|以后|再定|待定)", text)
    ):
        state["deferred_assignment"] = True
    elif re.search(r"名单已齐|人员已定|先指定(?:接收人|人员|使用人)|不(?:再)?先买后分配", text):
        state["deferred_assignment"] = False
    purpose = re.search(
        r"(?:用途(?:改为|改成|是|[：:])|用于|(?<!不)(?<!不是)(?<!并非)用来)"
        r"\s*([^，。；！？]+)",
        text,
    )
    if purpose:
        state["purpose"] = purpose[1].strip()[:500]
    return state


def _recipient_tokens(directory):
    department = directory["department_id"]
    same_dept = [p for p in directory["items"] if p["department_id"] == department]
    people_by_name = {}
    for person in same_dept:
        name = person.get("display_name")
        if name and name not in SELF_NAMES:
            people_by_name.setdefault(name, []).append(person["id"])
    tokens = {}
    for name, ids in people_by_name.items():
        if len(ids) == 1:
            tokens[name] = (ids[0], False)
    for person in same_dept:
        pid = person["id"]
        if pid and pid not in tokens and pid not in SELF_NAMES:
            tokens[pid] = (pid, True)
    if not tokens:
        return {}, r"(?!)"
    ordered = sorted(tokens, key=len, reverse=True)
    parts = [
        rf"(?<![A-Za-z0-9_-]){re.escape(tok)}(?![A-Za-z0-9_-]|部门|团队|组)"
        if tokens[tok][1] and re.fullmatch(r"[A-Za-z0-9_-]+", tok)
        else re.escape(tok)
        for tok in ordered
    ]
    return {token: pid for token, (pid, _) in tokens.items()}, f"(?:{'|'.join(parts)})"


def named_recipients(text, directory):
    tokens, token_pat = _recipient_tokens(directory)
    token_re = re.compile(token_pat)
    sep = r"(?:\s*(?:和|与|及|跟|还有|、|,|/|\+)\s*|\s+)"
    chain = rf"{token_pat}(?:{sep}{token_pat})*"
    prefix = (
        rf"(?:分配给|(?:人员|接收人|使用人|名单)\s*(?:是|为|改为|改成)?\s*[：:]?|给|为|供)"
        rf"\s*(?P<list>{chain})"
    )
    suffix = rf"(?P<list>{chain})\s*(?:已确定|已确认|使用|来用)"
    negation = re.compile(r"不|(?<!分)别|暂缓|待定|未定|换掉")
    result = []
    for raw_clause in re.split(r"[，。；！？;!?]", text):
        sub_clauses = raw_clause.split(",") if negation.search(raw_clause) else [raw_clause]
        for clause in sub_clauses:
            if negation.search(clause):
                continue
            for pattern in (prefix, suffix):
                for match in re.finditer(pattern, clause):
                    for tok_match in token_re.finditer(match.group("list")):
                        result.append(tokens[tok_match.group(0)])
    return list(dict.fromkeys(result))


def requirement_ask(state):
    if state.get("intent") == "withdrawn":
        return {"type": "withdrawn", "question": "采购办理已暂停。", "options": []}
    if state.get("condition_pending"):
        return {"type": "condition", "question": "请明确可核验的采购条件。", "options": []}
    if state.get("quantity_pending"):
        return {
            "type": "quantity",
            "question": "要办几席？",
            "options": [{"value": n, "label": f"{n} 席"} for n in range(1, 6)],
        }
    if state.get("budget_pending"):
        return {"type": "budget", "question": "本次最多可新增支付多少元？", "options": []}
    if state.get("assignees_over_quantity"):
        return {
            "type": "assignees",
            "question": "使用人数超过席位数，请调整席位数或名单。",
            "options": [],
        }
    return None


def catalog_matches(text, catalog):
    return [
        item
        for item in catalog
        if any(
            name and name.casefold() in text.casefold()
            for name in (item["item_id"], item["name"], item["name"].removesuffix("席位"))
        )
    ]


def require_resolved(state):
    if state.get("intent") == "withdrawn":
        raise ApprovalError(409, "assistant_procurement_intent_withdrawn")
    if state.get("condition_pending"):
        raise ApprovalError(409, "assistant_procurement_condition_unresolved")
    if state.get("quantity_pending"):
        raise ApprovalError(409, "assistant_procurement_quantity_unresolved")
    if state.get("budget_pending"):
        raise ApprovalError(409, "assistant_procurement_budget_unresolved")
    if state.get("assignees_over_quantity") or any(
        line.get("department_roster_issue") for line in state.get("lines", [])
    ):
        raise ApprovalError(409, "assistant_procurement_assignees_pending")
    if state.get("lines") and state.get("pending_line") is not None:
        raise ApprovalError(409, "assistant_procurement_item_required")


def project_goal(goal, business, user, sources, parents=None, history=()):
    text = user["content"]
    texts = [text, *history]
    if business != "procurement" or any(
        not any(span in source for source in texts)
        for span in (goal.quantity_text, goal.purpose_text)
    ):
        raise ApprovalError(422, "assistant_goal_source_unproven")
    current = requirement_update(text, started=True)
    if current.get("quantity_pending"):
        raise ApprovalError(422, "assistant_goal_quantity_unproven")
    match = re.fullmatch(
        r"([1-9][0-9]?|[一两二三四五六七八九十])\s*(?:位|名|个|席|套|份)?", goal.quantity_text
    )
    if not match:
        raise ApprovalError(422, "assistant_goal_quantity_unproven")
    raw = match[1]
    quantity = number(raw)
    if quantity > 10:
        raise ApprovalError(422, "assistant_goal_quantity_unproven")
    result = {
        "quantity": quantity,
        "purpose": goal.purpose_text,
        "assignee_ids": [],
        "item_ids": [],
        "requires_user_selection": True,
    }
    for ref in goal.items:
        item = sources.get(ref)
        if not item or item["kind"] != "item":
            raise ApprovalError(422, "assistant_goal_item_unproven")
        result["item_ids"].append(item["data"]["item_id"])
    for ref in goal.people:
        person = sources.get(ref)
        if not person or person["kind"] != "person":
            raise ApprovalError(422, "assistant_goal_person_unproven")
        name = person["data"].get("display_name")
        homonyms = [
            p
            for p in sources.values()
            if p["kind"] == "person" and p["data"].get("display_name") == name
        ]
        if not person_resolved(person, (parents or {}).get(ref), user):
            continue
        pid = person["data"]["person_id"]
        if (
            user.get("facts", {}).get("selected_person_id") == pid
            or (name and name in text and len(homonyms) == 1)
            or re.search(rf"(?<![A-Za-z0-9_-]){re.escape(pid)}(?![A-Za-z0-9_-])", text)
        ):
            result["assignee_ids"].append(pid)
    return result
