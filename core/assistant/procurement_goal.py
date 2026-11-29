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
)
START = re.compile(
    r"开始办理采购|申请采购|采购申请|(?:给|为|替)[^，。；！？]{1,20}(?:办|买|采购)|"
    r"(?:帮我|替我|请|我要|我想)(?:办理|买|订购|申请|采购)|"
    r"(?:买|订购|购买|新购|采购|办理?)\s*[0-9一两二三四五六七八九十几若干]"
)
CONDITIONAL = re.compile(
    r"(?:有|够)[^，。；！？]{0,16}(?:空(?:闲|余|席)|可复用|许可)"
    r"[^，。；！？]{0,12}(?:就|才|再).{0,16}(?:办|用|申请)|"
    r"(?:如果|要是|只有).{0,30}(?:复用|空席|许可).{0,18}(?:就|才|再).{0,12}(?:办|用|申请)"
)
OTHER_CONDITION = re.compile(r"(?:如果|要是|只有|除非).{1,60}(?:才|再|就)")
INQUIRY = re.compile(
    r"多少钱|什么价|怎么(?:买|办|采购)|如何|能否|有没有|有无|是否|采购制度|采购说明|"
    r"(?:吗|么)[？?]?$|先问|查一下|了解|估算|报价"
)
NEGATED = re.compile(
    r"(?:暂不|先不|不用|不要|不必|不想|不打算|不再|不考虑|无需|无须|别|不)"
    r"(?:再|先|直接|同意|允许|已经|需要|考虑|用|要|想|必|给|替|帮|为|我|您|你|\s){0,12}"
    r"(?:提交|办理?|采购|购买|订购|新购|补买|补购|买)"
)
TOPUP = re.compile(rf"(?:同意|允许|可以|只|最多|就)?\s*(?:补买|补购|买差额)\s*({NUMBER})\s*{UNITS}")
FILL = re.compile(
    r"(?:不足|不够|缺口|差额)[^，。；！？]{0,8}(?:补买|补购|新购|买)|"
    r"(?:补买|补购|新购|买)[^，。；！？]{0,6}(?:差额|缺口)"
)
BUDGET = re.compile(r"预算|最多(?:花|付|用)|不超过|不超|上限")
MONEY = re.compile(
    r"(?<![0-9.\-−])(?:人民币|[¥￥])?\s*"
    r"([0-9]+(?:\.[0-9]{1,2})?|[零一两二三四五六七八九十百千万]+)"
    r"\s*(万|千|百)?\s*(?:元|块(?:钱)?|人民币)"
)
SELF_RECIPIENT = re.compile(
    r"(?:给|为|替)我(?:自己|本人)?(?:用|使用)|我自己用|"
    rf"(?:其中\s*)?({NUMBER})\s*[席套份]\s*(?:分配)?给我(?:自己|本人)?(?=\s*[,，。；;！!？?]|\s*$)"
)


def number(raw):
    return int(raw) if raw.isascii() and raw.isdigit() else NUMBERS[raw]


def budget_cents(text):
    marker = BUDGET.search(text)
    if not marker:
        return False, None
    fragment = re.split(r"[，。；！？,;!?]", text[marker.end() :], maxsplit=1)[0]
    amount = MONEY.search(fragment)
    if not amount:
        return True, None
    if re.search(
        r"(?:负|[-−]\s*|(?:[0-9]|[十百千万])\s*(?:到|至|~|～|或))$",
        fragment[: amount.start()].rstrip(),
    ):
        return True, None
    raw, scale = amount.groups()
    if raw.isascii():
        value = Decimal(raw)
    else:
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
    unsupported = bool(OTHER_CONDITION.search(text)) and not conditional
    topup = TOPUP.search(affirmative)
    fill = FILL.search(affirmative)
    inquiry = bool(INQUIRY.search(text))
    denied_topup = any(
        NEGATED.search(clause) and re.search(r"补买|补购|新购|不够|缺口", clause)
        for clause in clauses
    )
    explicit = conditional or (bool(START.search(affirmative)) and not inquiry)
    if explicit and (conditional or not old.get("intent")):
        state["intent"] = "conditional" if conditional or unsupported else "start"
    if not (started or explicit or old):
        return {}
    if inquiry and not conditional:
        return state
    if conditional or unsupported:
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
    purpose = re.search(r"(?:用途(?:改为|改成|是|[：:])|用于)\s*([^，。；！？]+)", text)
    if purpose:
        state["purpose"] = purpose[1].strip()[:500]
    return state


def named_recipients(text, directory):
    department = directory["department_id"]
    same_dept = [p for p in directory["items"] if p["department_id"] == department]
    people_by_name = {}
    for person in same_dept:
        name = person.get("display_name")
        if name:
            people_by_name.setdefault(name, []).append(person["id"])
    tokens = {}
    for name, ids in people_by_name.items():
        if len(ids) == 1:
            tokens[name] = (ids[0], False)
    for person in same_dept:
        pid = person["id"]
        if pid and pid not in tokens:
            tokens[pid] = (pid, True)
    if not tokens:
        return []
    ordered = sorted(tokens, key=len, reverse=True)
    parts = [
        rf"(?<![A-Za-z0-9_-]){re.escape(tok)}(?![A-Za-z0-9_-]|部门|团队|组)"
        if tokens[tok][1] and re.fullmatch(r"[A-Za-z0-9_-]+", tok)
        else re.escape(tok)
        for tok in ordered
    ]
    token_pat = f"(?:{'|'.join(parts)})"
    token_re = re.compile(token_pat)
    sep = r"(?:\s*(?:和|与|及|跟|还有|、|,|/|\+)\s*|\s+)"
    chain = rf"{token_pat}(?:{sep}{token_pat})*"
    prefix = rf"(?:分配给|(?:人员|接收人|使用人)(?:是|为)?[：:]?|给|为|供)\s*(?P<list>{chain})"
    suffix = rf"(?P<list>{chain})\s*(?:已确定|已确认|使用|来用)"
    negation = re.compile(r"不|别|暂缓|待定|未定|换掉")
    result = []
    for raw_clause in re.split(r"[，。；！？;!?]", text):
        sub_clauses = raw_clause.split(",") if negation.search(raw_clause) else [raw_clause]
        for clause in sub_clauses:
            if negation.search(clause):
                continue
            for pattern in (prefix, suffix):
                for match in re.finditer(pattern, clause):
                    for tok_match in token_re.finditer(match.group("list")):
                        result.append(tokens[tok_match.group(0)][0])
    return list(dict.fromkeys(result))


def requirement_ask(state):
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
    if state.get("condition_pending"):
        raise ApprovalError(409, "assistant_procurement_condition_unresolved")
    if state.get("quantity_pending"):
        raise ApprovalError(409, "assistant_procurement_quantity_unresolved")
    if state.get("budget_pending"):
        raise ApprovalError(409, "assistant_procurement_budget_unresolved")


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
