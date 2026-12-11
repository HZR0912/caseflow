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
    rf"(?:^|[，,。；;])\s*(?:我)?想(?:先)?订\s*(?:{NUMBER})\s*[份席套个]|"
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
_BUDGET_WORDS = r"上限|最高|最多|不能超过|不超过|不超|封顶|是|为|[:：=]"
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
_PURPOSE_REPLACE = r"(?:把|将)\s*(?:用途|用处)\s*(?:换[成为]|替换[成为])"
_PURPOSE_REPLACE_FALLBACK = r"(?:改|修改)(?:一下)?\s*(?:用途|用处)\s*[，,]\s*(?:写成|改成|改为)"
_SPOKEN_DEFER = re.compile(
    r"(?:名单|使用人|人员)\s*(?:我)?\s*(?:下周|稍后|之后|以后)\s*再(?:给|定|补)"
    r"[，,]\s*先(?:别|不要)分(?:配)?给个人"
)
_SPOKEN_PURPOSE = re.compile(
    r"(?:^|[，,；;])\s*(?P<value>(?:下季度)?跑[^，,。；;！？!?]+?)(?:用)?(?=[，,。；;]|$)"
)
_DEFERRED_NEGATION = re.compile(r"(?:不再|不|别再|别|不要再|不要)\s*先买后分配")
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
    if marker[0] == "预算":
        fragment = re.sub(r"\s*(?:以内|封顶)$", "", fragment).strip()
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


_HYPOTHETICAL_DRAFT_CHANGE = re.compile(
    r"^\s*(?:(?:请问|想问一下|我想问)\s*)?"
    r"(?:(?:这个价(?:格)?|现在的价(?:格)?|这份(?:采购)?草稿)\s*)?"
    r"(?:如果|假如|假设|要是|若)\s*"
    r"(?:把|将)?\s*(?:(?:数量|席位数|商品|使用人|名单)\s*)?"
    r"(?:换给|换[成为]?|改配|改[成为]?|调整[到为成]?|替换[成为]?)"
    r"(?P<target>[^，,。；;！？!?\n]+)"
)
_HYPOTHETICAL_QUESTION = re.compile(r"(?:呢|吗|么|如何|怎样|多少钱|多少元|什么价(?:格)?|[？?])")
_DRAFT_CHANGE_DIRECTIVE = re.compile(
    r"(?:才|就|再|请|麻烦|直接|确认|明确|照此|记得)\s*"
    r"(?:帮我\s*)?(?:起草|提交|下单|办理|采购|购买|买|修改|更改|改[成为]|换[成为]|调整)|"
    r"(?:^|[，,。；;])\s*(?:把|将)?(?:数量|席位数|商品|名单|使用人)\s*(?:改|换|调整)"
)


def is_hypothetical_draft_question(text):
    """A proposed variation asked as a question, not an instruction to edit or draft."""
    match = _HYPOTHETICAL_DRAFT_CHANGE.match(text)
    return bool(
        match
        and match["target"].strip()
        and _HYPOTHETICAL_QUESTION.search(text, match.start("target"))
        and not _DRAFT_CHANGE_DIRECTIVE.search(text[match.start("target") :])
    )


PREFER_REUSE = re.compile(r"优先.{0,4}复用|先复用|先用(?:现有|已有|空闲)许可")


def reuse_with_preference(state):
    if (
        "required" in (state.get("reuse"), state.get("reuse_mode"))
        or state.get("hard_condition") is True
        or state.get("shortfall_policy") == "block"
    ):
        return "required"
    return "preferred"


def requirement_update(text, previous=None, *, started=False):
    """Derive user authorization from the current turn, never from a model or draft JSON."""
    text = text.strip()
    old = previous or {}
    if is_hypothetical_draft_question(text):
        return dict(old)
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
    elif PREFER_REUSE.search(text):
        state.update(reuse=reuse_with_preference(state), topup="none", topup_limit=None)
    if re.search(r"只(?:用|复用)|仅(?:用|复用)", text):
        state.update(reuse="required", topup="none", topup_limit=None)
    elif denied_topup:
        state.update(reuse=reuse_with_preference(state), topup="none", topup_limit=None)
    elif topup and reuse_with_preference(state) != "required":
        state.update(reuse="preferred", topup="fixed", topup_limit=number(topup[1]))
    elif _TOPUP_BOUND.search(affirmative):
        state.update(reuse=reuse_with_preference(state), topup="none", topup_limit=None)
    elif fill and reuse_with_preference(state) != "required":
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
    if _DEFERRED_NEGATION.search(text):
        state["deferred_assignment"] = False
    elif (
        _SPOKEN_DEFER.search(text)
        or re.search(r"先买后分配|先买.{0,25}(?:后|再)(?:分配|指定)", text)
        or (
            re.search(r"(?:现在|先|立即)(?:购买|采购|买)", text)
            and re.search(r"(?:人员|接收人|使用人).{0,8}(?:下周|稍后|之后|以后|再定|待定)", text)
        )
    ):
        state["deferred_assignment"] = True
    elif re.search(r"名单已齐|人员已定|先指定(?:接收人|人员|使用人)", text):
        state["deferred_assignment"] = False
    if re.search(rf"{_PURPOSE_REPLACE}|{_PURPOSE_REPLACE_FALLBACK}", text):
        from core.assistant.procurement_dialogue import explicit_purpose

        if new_purpose := explicit_purpose(text):
            state["purpose"] = new_purpose
    elif purpose := re.search(
        r"(?:(?:用途|用处)(?:改为|改成|是|[：:])|用于|(?<!不)(?<!不是)(?<!并非)用来)"
        r"\s*([^，。；！？]+)",
        text,
    ):
        state["purpose"] = purpose[1].strip()[:500]
    elif (spoken := _SPOKEN_PURPOSE.search(text)) and (
        _SPOKEN_DEFER.search(text) or spoken[0].rstrip("，,。；;").endswith("用")
    ):
        state["purpose"] = spoken["value"].strip()[:500]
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


RESTORED = "restored_requirement"
RECHECK = "condition_recheck_required"
PREDICATES = "restored_condition_predicates"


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
    if state.get(PREDICATES):
        return {"type": "condition", "question": "请重新核验这项采购条件。", "options": []}
    if state.get(RESTORED):
        lines = state.get("lines", [])
        if not lines or any(not line.get("item_id") for line in lines) or state.get("pending_line"):
            return {"type": "item", "question": "这次需要采购哪款商品？", "options": []}
        if any(
            line.get("restore_assignees_pending")
            or (
                not state.get("deferred_assignment")
                and len(line.get("assignee_ids") or []) < (line.get("quantity") or 0)
            )
            for line in lines
        ):
            return {"type": "assignees", "question": "请补充使用人名单。", "options": []}
        if not state.get("purpose"):
            return {"type": "purpose", "question": "这次采购的用途是什么？", "options": []}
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
        line.get("department_roster_issue") or line.get("restore_assignees_pending")
        for line in state.get("lines", [])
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
