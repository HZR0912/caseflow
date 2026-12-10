"""Apply ordinary procurement dialogue using only the visible catalog and directory."""

import re
from itertools import pairwise
from typing import Literal

from core.assistant.procurement_goal import (
    _DEFERRED_NEGATION,
    _PURPOSE_REPLACE,
    _PURPOSE_REPLACE_FALLBACK,
    _SPOKEN_DEFER,
    _STOCK,
    BUDGET,
    CONDITIONAL,
    FILL,
    FUZZY,
    INQUIRY,
    MONEY,
    NAMED_PURCHASE_APPLICATION,
    NEGATED,
    NO_NEW_PURCHASE,
    NUMBER,
    PREFER_REUSE,
    QUANTITY,
    RESTORED,
    SELF_NAMES,
    START,
    UNITS,
    _recipient_tokens,
    budget_cents,
    is_draft_request,
    is_hypothetical_draft_question,
    named_recipients,
    number,
    requirement_ask,
    requirement_update,
    reuse_with_preference,
)
from core.assistant.restore_rules import assign_line_ids, reuse_mode

_ASCII_CLAUSE = (
    r",\s*(?=(?:分别给|分配给|给|为|用途|用于|用来|预算|改|人员|名单|使用人|去掉|再|换成|第|以及))"
)
_CLAUSES = re.compile(r"[，。；！？;!?]|" + _ASCII_CLAUSE)
_PRODUCT_JOIN = re.compile(rf"(?<=[\w])\s*(?=(?:以及|和|及)\s*(?:{NUMBER})\s*{UNITS})")
_WHOLE_PURCHASE = (
    r"(?:(?:本次|这次|这笔|当前|整个|该)\s*(?:采购|申请|需求|订单|办理)|本单|这单|整单)"
)
_CANCEL_PURCHASE = r"(?:取消|撤回|放弃)(?:掉)?"
_WITHDRAW = re.compile(
    rf"^(?:我\s*)?(?:先\s*)?(?:{_CANCEL_PURCHASE}\s*{_WHOLE_PURCHASE}(?:了)?|"
    rf"{_WHOLE_PURCHASE}\s*(?:就\s*)?(?:我\s*(?:决定\s*)?)?(?:先\s*)?"
    rf"(?:{_CANCEL_PURCHASE}(?:了)?|不要了|不继续(?:办理|采购)?了))\s*(?:吧)?$|"
    r"(?:暂缓|暂停|取消|撤回|停止|终止|放弃)(?:本次|这次|当前|这笔|该)?(?:办理|采购|购买|申请|订单)"
    r"|(?:先|暂时)?(?:别|不再|不要|不用|暂不|先不|不想|不打算|不考虑)"
    r"(?:再|先|继续)?(?:买|采购|办理?)(?:了(?!会|后)|(?=\s*[,，。；;！!？?]|$))"
    r"|(?:先\s*取消\s*)?不买了(?!会|后)"
)
_RESUME = re.compile(r"(?:继续|恢复)(?:办理)?采购|继续办理|继续买")
_APPEND = re.compile(r"顺便|追加|另买|另外|再(?:加|买|购买|采购|订购)|加购|同时(?:买|采购)")
_UNSPECIFIED_APPEND = re.compile(
    r"另买|另外.{0,8}(?:买|订|加)|(?:再|另|追加).{0,12}(?:其他|别的|另一款|另一种)"
)
_ADD_QUANTITY = re.compile(rf"(?:再加|加上|增加|多加|再买|追加)\s*(?:{NUMBER})\s*{UNITS}")
_BARE_QUANTITY = re.compile(rf"(?:选|就|要)?\s*(?:{NUMBER})\s*{UNITS}?")
_BARE_ROSTER = re.compile(r"[\w\s、，,/+\-]+")
_REVOKE_TOPUP = re.compile(
    r"(?:撤回|取消|收回).{0,5}(?:补买|补购|新购)(?:授权)?"
    r"|(?:别|先不|暂不|不再|不用|不必|不要|不同意|不授权|不允许|不考虑|不准|禁止)"
    r"(?:再|先)?(?:补买|补购|新购)"
)
_REPLACE_SKU = re.compile(r"(?:换成|换为|替换为|改买|改订|改购|改用|改成|改为)\s*$")
_ORDINAL = re.compile(rf"第\s*({NUMBER})\s*(?:个(?:商品)?|项|行|款|种)")
_PURPOSE = re.compile(
    rf"{_PURPOSE_REPLACE}\s*[：:]?\s*|"
    r"(?:(?:用途|用处)\s*(?:都|统一|一起)?\s*(?:改[成为]|调整[为到]|补充(?:为|成|上)?|补[为成上]|"
    r"设为|定为|填写为|修改为|写成|填为|是|为|[：:])\s*[：:]?"
    r"|用途\s*(?=[“‘「『《\"'])|用于|(?<!不)(?<!不是)(?<!并非)用来)\s*"
)
_PURPOSE_QUOTES = dict(zip("“‘「『《\"'", "”’」』》\"'", strict=True))
_BUDGET = re.compile(rf"(?:金额|费用|支出|价格)上限|{BUDGET.pattern}")
_ROSTER_SET = re.compile(r"(?:名单|使用人|接收人|人员)\s*(?:改[成为]|换成|调整为|是|为|[：:])")
_SPOKEN_ROSTER_HEAD = re.compile(r"^名单\s*(?:定了|确定了|没定|未定|还没定|不定了)\s*[，,]")
_SPOKEN_ROSTER = re.compile(
    r"^名单\s*(?:定了|确定了)\s*[，,]\s*(?P<names>[^。；;！？!?\n]+?)\s*各(?:自)?\s*(?:一|1)\s*席(?:位)?"
    r"\s*[。！!]?\s*$"
)


def is_spoken_roster_turn(text):
    return bool(_SPOKEN_ROSTER_HEAD.match(text.strip()))


def uses_spoken_draft_edit(text):
    return (
        is_spoken_roster_turn(text)
        or bool(re.search(_PURPOSE_REPLACE, text))
        or bool(_DEFERRED_NEGATION.search(text))
    )


def _spoken_roster_names(text):
    if match := _SPOKEN_ROSTER.fullmatch(text.strip()):
        raw = match["names"]
        if not re.search(r"不要|别给|不给|不选|不是|待定|没定|未定|(?:换|改|替)成", raw):
            return raw
    return None


_GIVE_LIST = re.compile(r"(?:分配给|分别给|分给|给)\s*(?!\s)")
_ROSTER_EDIT = re.compile(
    r"(?P<replace>把|将)\s*(?P<old>.+?)\s*(?:换成|换为|替换为|替换成|改成)\s*(?P<new>.+)"
    r"|(?P<remove>去掉|删掉|删除|移除|撤掉|不要给|(?<!分)别给|不再给)\s*(?P<removed>.+)"
    r"|(?P<add>加上|加给|再加|补上|加入|新增)\s*(?P<added>.+)"
)
_NEGATED_EDIT = re.compile(
    r"(?:别|不要|不用|无须|无需|不必|不再|不|不能|并非)(?:再|先|直接|帮我)?\s*"
    r"(?:把|将|去掉|删掉|删除|移除|撤掉|换成|换为|替换|改成|改为|增加|追加|加上)"
)
_SELF_RECIPIENTS = (*SELF_NAMES, "自己")
_SELF_NAME = "|".join(_SELF_RECIPIENTS)
_PRONOUN = rf"(?:他们|她们|这两位|这几位|两人|他|她|这位|那位|此人|{_SELF_NAME})"
_ALLOCATION_MARKER = re.compile(
    r"分配给|分别给|分给|给|(?<!改)(?<!换)(?<!调整)为(?!了)|替(?!换)|帮(?!忙)"
)
_ALLOCATION_QUANTITY = rf"(?!(?<=[A-Za-z0-9_-])[0-9])(?:{NUMBER})\s*{UNITS}"
_ALLOCATION_SKU = r"[`“‘「『《\"']?[A-Za-z0-9_-]+-seat(?![A-Za-z0-9_-])"
_ALLOCATION_PRODUCT_NAME = (
    rf"[`“‘「『《\"']?[\u3400-\u9fff]{{1,24}}(?:席位|许可)[`”’」』》\"']?"
    rf"(?=\s*(?:{_ALLOCATION_QUANTITY}|$))"
)
_EACH_WORDS = r"每(?:个)?人(?:\s*(?:分别|各自|各))?|各自|各|分别"
_DISTRIBUTIVE_REFERENCE = re.compile(r"每(?:个)?人|各自")
_DISTRIBUTIVE_ANTECEDENT = re.compile(
    rf"(?P<names>.+?)\s*(?P<count>{NUMBER})\s*(?:个?人|位)\s*都(?:要|需要)\s*"
    r"(?:跑|运行)\s*(?:CI\s*|持续集成)?(?:流水线|构建|测试)", re.I
)
_ALLOCATION_EACH = rf"(?:(?P<each>{_EACH_WORDS})\s*)?"
_RECIPIENT_JOIN_TAIL = re.compile(r"(?:以及|还有|和|与|及|跟|[、,/+])\s*$")
_OBJECT_BACKED_PURCHASE = re.compile(
    rf"{_ALLOCATION_EACH}(?:申请(?:采购)?|办理|购买|订(?:购)?|采购|买|办|开|来|预留|留|分配|配置|配|复用)"
    rf"\s*(?={_ALLOCATION_QUANTITY}|{_ALLOCATION_SKU}|{_ALLOCATION_PRODUCT_NAME})",
    re.IGNORECASE,
)
_DIRECT_ALLOCATION_OBJECT = re.compile(
    rf"{_ALLOCATION_EACH}(?:{_ALLOCATION_QUANTITY}"
    rf"(?=\s*(?:{_ALLOCATION_SKU}|{_ALLOCATION_PRODUCT_NAME}|(?:来使用|来用|使用|用)?$))|"
    rf"(?<![A-Za-z0-9_-]){_ALLOCATION_SKU})",
    re.IGNORECASE,
)
_RECIPIENT_BRIDGE = re.compile(r"(?:(?P<link>然后|另外|以及|并且|再|并)|[和与及])?[\s、,]*$")
_REQUESTER = re.compile(rf"(?:{_SELF_NAME})\s*(?:办理?|购买|订购|采购|申请|买|预留|留)")
_RECIPIENT_USE = re.compile(r"\s*(?:来使用|来用|使用|用)$")
_DEPT_RECIPIENT = re.compile(r"(?P<department>[\w -]{1,24}(?:部门|部|组|团队))\s*的\s*(?P<name>.+)")
_DEPARTMENT_ROSTER = re.compile(
    rf"(?:本|我们)部门\s*(?:的\s*)?(?P<count>{NUMBER})\s*[位名个]\s*(?:普通\s*)?员工"
)
_ANNOTATED_RECIPIENT_ID = re.compile(r"[^()（）]+\s*[(（]\s*([A-Za-z0-9_-]{1,64})\s*[)）]")
_EXPLICIT_RECIPIENT = re.compile(r"[A-Za-z0-9_-]{1,64}|[\u3400-\u9fff·]{2,5}")
_UNSPECIFIED_RECIPIENT = re.compile(r"[一几某][位个名].*|(?:这|那)?(?:同事|员工|新人)")
_RECIPIENT_JOIN = re.compile(r"\s*(?:和|与|及|跟|还有|、|[，,/+])\s*|\s+(?![\s(（])")
_OVERVIEW = re.compile(
    r"采购(?:政策|规则|流程|进度)|(?:查|问|看|告诉我).{0,12}(?:库存|价格|进度|状态|草稿)"
    r"|(?:库存|价格|进度|状态|草稿).{0,8}(?:怎么样|怎样|如何|多少|哪|什么)"
    r"|(?:查|列出|复述|核对).{0,8}(?:采购需求|整单|清单)|(?:提交|审批)了(?:没|吗|没有)"
    r"|有什么影响|要不要|能不能|(?:采购单|申请|订单).{0,8}(?:到哪|进展)"
    r"|现价|(?:当前|现在)的价格|审批.{0,6}(?:进度|进展|到哪|通过没)"
)
_LINE_FIELDS = (
    "item_id",
    "quantity",
    "assignee_ids",
    "reuse",
    "topup",
    "topup_limit",
    "quantity_pending",
    "condition_pending",
    "self_reference",
)
_MAX_LINES = 5


def _question_cue(text):
    text = text.rstrip(" \t\r\n。！!")
    return (
        is_hypothetical_draft_question(text)
        or INQUIRY.search(text)
        or _OVERVIEW.search(text)
        or text.endswith(("？", "?"))
    )


_DIRECTIVE_CLAUSE = re.compile(r"([^，,。；！？;!?\n]+)([，,。；！？;!?\n]*)")
_DIRECTIVE_QUOTE = re.compile(r'“[^”]*”|‘[^’]*’|「[^」]*」|『[^』]*』|"[^"\n]*"')
_REPORTED_DIRECTIVE = re.compile(
    r"我听说|(?:同事|对方|别人|有人|他们|她们|他|她).{0,8}(?:建议|提议|说|要求|主张)"
)
_REPORTED_TAIL = re.compile(rf"{_REPORTED_DIRECTIVE.pattern}\s*[:：]?\s*$")
_NON_DIRECTIVE_PREFIX = re.compile(
    r"(?:不|别|不要|不用|无需|无须|没有|并非|不是)(?:说|考虑|打算)?(?:想|要)?\s*$"
    r"|(?:如果|要是|若)\s*$"
)
_AVAILABLE_STOCK = r"(?:(?:现有|已有|可用|可复用|闲置)(?:的)?\s*){1,2}(?:席位|库存|许可|存量)"
_STOCK_REFERENCE = rf"(?:{_AVAILABLE_STOCK}|{_STOCK}|存量|余量)"
_SEAT_SHORTFALL = (
    r"不足以覆盖|达不到|(?:无法满足|不满足)(?:(?:本次|这次|采购)?需求|要求)?|"
    r"不足|不够用?|凑不齐|不满|少于|缺"
)
_STOCK_SHORTFALL = re.compile(rf"{_SEAT_SHORTFALL}|没有|无(?=\s*{_AVAILABLE_STOCK})")
_SEAT_COUNT = rf"(?:{NUMBER})\s*席(?:位)?"
_STOCK_TEST = re.compile(
    rf"(?:没有|无)\s*{_AVAILABLE_STOCK}|"
    rf"(?:{_STOCK_REFERENCE}|席位(?=\s*(?:数量)?\s*(?:{_STOCK_SHORTFALL.pattern}|够|充足|达到)))"
    rf".{{0,16}}?(?:{_STOCK_SHORTFALL.pattern}|足够|够|充足|达到)|"
    rf"(?:缺|没有|不足|不够|足够(?:的)?).{{0,8}}{_STOCK_REFERENCE}|"
    r"(?:缺(?:少)?|没有|不足|不够|足够(?:的)?)\s*(?:现有)?席位|"
    rf"没有\s*{_SEAT_COUNT}\s*可用|(?:{_SEAT_SHORTFALL})\s*{_SEAT_COUNT}"
)
_CONDITION_LEAD = re.compile(r"如果|要是|倘若|若|一旦|只有|除非|(?:^|\s)如")
_STOP_MODIFIER = r"(?:直接|立即|马上|一律|先)"
_STOCK_TIMING = rf"时(?=\s*(?:$|请|就|则|{_STOP_MODIFIER}))"
_STOCK_BRANCH = re.compile(
    rf"\s*(?:否则|不然|的话|{_STOCK_TIMING}|(?:那(?:么)?)?(?:才|就|则|便|即(?=\s*$)))"
)
_STOCK_TEST_TAIL = rf"\s*(?:(?:{NUMBER})\s*(?:席位|[席位套份]))?\s*"
_STOCK_TEST_BRANCH = re.compile(_STOCK_TEST_TAIL + _STOCK_BRANCH.pattern)
_STOCK_TEST_END = re.compile(_STOCK_TEST_TAIL + r"(?:的话|时)?\s*$")
_STOCK_POLITE_STOP = re.compile(
    _STOCK_TEST_TAIL + rf"(?:请(?:\s*{_STOP_MODIFIER})?|{_STOP_MODIFIER})\s*$"
)
_STOCK_CONCESSION = re.compile(r"不管|无论|即使|即便|哪怕")
_OWN_DIRECTIVE = re.compile(
    r"算了|还是决定|另外|另行|另(?=\s*$)|顺便|但(?:是)?(?:我(?:决定|要求)?|还是)|我决定"
)
_EXPLICIT_TOPUP_RECALL = re.compile(r"(?:撤回|取消|收回)")
_HARD_REUSE = re.compile(
    r"(?:(?:本次|这次|请|明确)\s*)*"
    r"(?:(?:只能|只可(?:以)?|只允许|仅限|必须|务必)\s*(?:复用|使用|用)|(?:只|仅)(?:复用|使用|用))"
    rf"\s*(?:{_AVAILABLE_STOCK}|现有(?:的)?(?:库存|席位|许可)?|存量(?:库存|席位|许可)?|"
    r"库存|(?:空闲|空余)(?:席位|许可))"
)
_SHORTFALL_POLICY_LINK = re.compile(r"(?:并且|并|而且|且|也|同时)?\s*绝?")
_UNMATCHED_SHORTFALL_POLICY = re.compile(
    _SHORTFALL_POLICY_LINK.pattern + r"\s*不(?:再|要|用|必)?(?:补购|补买|新购|追加采购)"
)


def _conditional_revocation(action, match, previous, *, topup, previous_consequent=False):
    prefix = _OWN_DIRECTIVE.split(action[: match.start()])
    local = prefix[-1]
    previous = previous if len(prefix) == 1 else ""
    previous_consequent = previous_consequent and len(prefix) == 1
    if topup and _EXPLICIT_TOPUP_RECALL.match(match[0]):
        return False
    shortfall_policy = topup and bool(_SHORTFALL_POLICY_LINK.fullmatch(local))
    if _STOCK_CONCESSION.search(local):
        return False
    if topup:
        hard_reuse = _HARD_REUSE.match(local)
        if (shortfall_policy and _HARD_REUSE.fullmatch(previous)) or (
            hard_reuse and _SHORTFALL_POLICY_LINK.fullmatch(local, hard_reuse.end())
        ):
            return True
    stock = _STOCK_TEST.search(local)
    if stock and (
        _STOCK_TEST_BRANCH.match(local, stock.end())
        or (
            match[0] == "停止办理"
            and _STOCK_SHORTFALL.search(stock[0])
            and _STOCK_POLITE_STOP.match(local, stock.end())
        )
        or (
            _CONDITION_LEAD.search(local[: stock.start()])
            and _STOCK_TEST_END.match(local, stock.end())
        )
    ):
        return True
    if _STOCK_CONCESSION.search(previous):
        return False
    previous_stock = _STOCK_TEST.search(previous)
    previous_condition = previous_stock or CONDITIONAL.search(previous)
    # A second branch can omit the stock noun already named before the comma.
    shortfall = _STOCK_SHORTFALL.search(local)
    if (
        shortfall
        and _STOCK_TEST_BRANCH.match(local, shortfall.end())
        and (previous_condition or re.search(_STOCK_REFERENCE, previous))
    ):
        return True
    if not previous_condition:
        return previous_consequent and shortfall_policy
    if _STOCK_BRANCH.match(local):
        return True
    if previous_stock and _STOCK_TEST_END.match(previous, previous_stock.end()):
        return bool(_STOCK_SHORTFALL.search(previous_stock[0]) or _CONDITION_LEAD.search(previous))
    return shortfall_policy


def _directive_parts(text, pattern):
    # Mask quoted language without shifting offsets; only a comma can link adjacent clauses.
    visible = _DIRECTIVE_QUOTE.sub(lambda match: " " * len(match[0]), text)
    parts = []
    previous = ""
    previous_consequent = False
    topup = pattern is _REVOKE_TOPUP
    for clause in _DIRECTIVE_CLAUSE.finditer(visible):
        body, punctuation = clause.groups()
        action = _action_part(body)
        # Keep comma-linked shortfall policies with their consequent, even if the
        # policy wording is not itself a revocation candidate.
        consequent = (
            topup
            and (previous_consequent or _HARD_REUSE.fullmatch(previous))
            and bool(_UNMATCHED_SHORTFALL_POLICY.fullmatch(action))
        )
        if not _question_cue(body + punctuation):
            for match in pattern.finditer(action):
                prefix = _OWN_DIRECTIVE.split(action[: match.start()])
                if (
                    _NON_DIRECTIVE_PREFIX.search(prefix[-1])
                    or _REPORTED_DIRECTIVE.search(prefix[-1])
                    or (
                        len(prefix) == 1
                        and not prefix[0].strip()
                        and _REPORTED_TAIL.search(previous)
                    )
                ):
                    continue
                if _conditional_revocation(
                    action,
                    match,
                    previous,
                    topup=topup,
                    previous_consequent=previous_consequent,
                ):
                    consequent = consequent or topup
                    continue
                parts.append(text[clause.start() : clause.end()].strip())
                consequent = False
                break
            else:
                if topup and not consequent:
                    consequent = any(
                        _conditional_revocation(action, match, previous, topup=False)
                        for match in _WITHDRAW.finditer(action)
                    )
            previous = action
        else:
            previous = ""
            consequent = False
        if punctuation.strip() not in {"，", ","}:
            previous = ""
            consequent = False
        previous_consequent = consequent
    return parts


def revocation_kind(text) -> Literal["purchase", "topup"] | None:
    """Recognize an explicit revocation, even alongside a separate inquiry."""
    if _directive_parts(text, _WITHDRAW):
        return "purchase"
    if _directive_parts(text, _REVOKE_TOPUP):
        return "topup"
    return None


def is_procurement_question(text) -> bool:
    """Whether the turn is read-only; withdrawal takes precedence over consultation."""
    return revocation_kind(text) is None and bool(_question_cue(text.strip()))


def is_department_roster_answer(text: str) -> bool:
    """A standalone roster answer, without question punctuation or other directives."""
    return bool(_DEPARTMENT_ROSTER.fullmatch(text.strip().rstrip("。！!").rstrip()))


def has_department_roster_request(text: str) -> bool:
    """Recognize a roster request for intake; processing still needs a catalog and directory."""
    return not is_procurement_question(text) and (
        is_department_roster_answer(text)
        or any(_DEPARTMENT_ROSTER.search(raw) for raw in _explicit_recipient_slots(text))
    )


def department_roster_issue(state: dict) -> Literal["unavailable", "count_mismatch"] | None:
    """Safe reason for follow-up, without revealing the directory's membership or size."""
    lines = _load_lines(state).values()
    issues = {line.get("department_roster_issue") for line in lines}
    if "unavailable" in issues:
        return "unavailable"
    if "count_mismatch" in issues:
        return "count_mismatch"
    return None


def _mentions(text, catalog):
    candidates = {}
    for item in catalog:
        item_id, name = item["item_id"], item["name"]
        aliases = {item_id, name, name.removesuffix("席位")}
        for alias in aliases - {""}:
            pattern = re.escape(alias)
            if re.fullmatch(r"[A-Za-z0-9_-]+", alias):
                pattern = rf"(?<![A-Za-z0-9_-]){pattern}(?![A-Za-z0-9_-])"
            for match in re.finditer(pattern, text, re.IGNORECASE):
                candidates.setdefault(match.span(), set()).add(item_id)
    end = 0
    for (start, stop), ids in sorted(
        candidates.items(), key=lambda pair: (pair[0][0], -pair[0][1])
    ):
        if start >= end:
            end = stop
            if len(ids) == 1:
                yield start, stop, next(iter(ids))


def _ordinary_draft(state):
    draft = state.get("draft")
    return draft if draft and not draft.get("revision_of") else None


def _load_lines(state):
    if state.get("lines"):
        lines = {line["item_id"]: dict(line) for line in state["lines"]}
    else:
        draft = _ordinary_draft(state)
        lines = {line["item_id"]: dict(line) for line in draft["lines"]} if draft else {}
        legacy = {key: state[key] for key in _LINE_FIELDS if key in state}
        key = legacy.get("item_id") or (next(iter(lines)) if len(lines) == 1 else None)
        if key is not None or (not lines and legacy):
            lines.setdefault(key, {"item_id": key}).update(legacy)
    if (pending := state.get("pending_line")) is not None:
        selected = state.get("item_id")
        key = selected if selected and not state.get("lines") else None
        lines.setdefault(key, dict(pending))
    return lines


def _product_clauses(text, catalog):
    for part in _CLAUSES.split(text):
        candidates = _PRODUCT_JOIN.split(part)
        if len(candidates) > 1 and all(
            list(_mentions(candidate, catalog)) for candidate in candidates
        ):
            yield from candidates
        else:
            yield part


def _sync_reuse_mode(line):
    if reuse_mode(line) == "required":
        line["reuse"] = "required"
    if "reuse_mode" in line:
        reuse = line.get("reuse")
        line["reuse_mode"] = "preferred" if reuse is True else reuse or "none"


def _sync_draft(state, lines):
    draft = _ordinary_draft(state)
    if not draft:
        return
    draft_lines = []
    for item_id, line in lines.items():
        quantity = line.get("quantity")
        ids = line.get("assignee_ids", [])
        if not item_id or quantity is None or len(ids) > quantity:
            state["draft"] = {**draft, "purpose": state.get("purpose", draft.get("purpose", ""))}
            return
        draft_lines.append(
            dict(
                item_id=item_id,
                quantity=quantity,
                assignee_ids=ids,
                reuse=line.get("reuse") not in (None, False, "none"),
            )
        )
    if draft_lines:
        state["draft"] = {**draft, "lines": draft_lines, "purpose": state.get("purpose", "")}


def _project_lines(state, lines):
    for key in _LINE_FIELDS:
        state.pop(key, None)
    if lines:
        for item_id, line in lines.items():
            line.update(item_id=item_id)
            _sync_reuse_mode(line)
            for key in ("quantity", "reuse", "topup_limit"):
                line.setdefault(key, None)
            line.setdefault("assignee_ids", [])
            line.setdefault("topup", "none")
        if len(lines) == 1:
            state.update(
                {
                    key: line[key]
                    for key in _LINE_FIELDS
                    if key in line and (key != "item_id" or line[key] is not None)
                }
            )
        else:
            for key in ("condition_pending", "quantity_pending"):
                state[key] = any(line.get(key) for line in lines.values())
    if state.get(RESTORED):
        state["next_line_seq"] = assign_line_ids(list(lines.values()), state["next_line_seq"])
    if resolved := [line for key, line in lines.items() if key is not None]:
        state["lines"] = resolved
    elif state.get(RESTORED):
        state["lines"] = []
    else:
        state.pop("lines", None)
    if None in lines:
        state["pending_line"] = {key: val for key, val in lines[None].items() if key != "item_id"}
    else:
        state.pop("pending_line", None)
    state["assignees_over_quantity"] = any(
        line.get("quantity") is not None and len(line["assignee_ids"]) > line["quantity"]
        for line in lines.values()
    )
    _sync_draft(state, lines)
    state["ask"] = requirement_ask(state)


def _roster(text, line, directory, subject_id, *, bare=False):
    ids = line.get("assignee_ids", [])
    tokens, token_pattern = _recipient_tokens(directory)
    visible = {
        p["id"] for p in directory["items"] if p["department_id"] == directory["department_id"]
    }
    person = rf"(?:{token_pattern}|{_PRONOUN})"

    def resolve(raw):
        return resolve_names(re.split(r"\s*(?:和|与|及|跟|还有|、|[，,/+])\s*|\s+", raw.strip()))

    def resolve_names(names):
        result = []
        for name in names:
            if name in _SELF_RECIPIENTS:
                if subject_id not in visible:
                    return []
                result.append(subject_id)
            elif name in tokens:
                result.append(tokens[name])
            elif (
                name in {"他们", "她们", "这两位", "这几位", "两人"} and ids and set(ids) <= visible
            ):
                result.extend(ids)
            elif name in {"他", "她", "这位", "那位", "此人"}:
                recent = line.get("last_assignee_id") or (ids[0] if len(ids) == 1 else None)
                if recent not in visible or recent not in ids:
                    return []
                result.append(recent)
            else:
                return []
        return list(dict.fromkeys(result))

    if bare:
        known = resolve(text)
        return list(dict.fromkeys([*ids, *known])), known, not known
    edit = _ROSTER_EDIT.search(text)
    # Match full roster edits so an unauthorized target cannot fall through to an add.
    if edit and edit["replace"]:
        old = resolve(edit["old"])
        new = resolve(edit["new"].strip())
        if old:
            if len(old) == len(new) == 1 and old[0] in ids and (new == old or new[0] not in ids):
                return (
                    [new[0] if pid == old[0] else pid for pid in ids],
                    new,
                    False,
                )
            return ids, [], True
    if edit and edit["remove"]:
        removed = resolve(edit["removed"])
        return [pid for pid in ids if pid not in removed], [], not removed
    if edit and edit["add"] and re.match(person, edit["added"]):
        known = resolve(edit["added"])
        return list(dict.fromkeys([*ids, *known])), known, not known
    if match := _ROSTER_SET.search(text):
        known = resolve(text[match.end() :].lstrip(" ：:"))
        return (known, known, False) if known else (ids, [], True)
    slots = list(_allocation_slots(text))
    if slots:
        known = []
        for raw in slots:
            names = _scoped_recipient_names(raw, tokens, directory["department_id"])
            resolved = resolve_names(names) if names else []
            if not resolved:
                return ids, [], True
            known.extend(resolved)
        known = list(dict.fromkeys(known))
        return list(dict.fromkeys([*ids, *known])), known, False
    known = named_recipients(text, directory)
    if not re.search(r"不要给|(?<!分)别给|不再给", text):
        if match := re.search(rf"(?:分配给|给)\s*({_PRONOUN})(?![自己们])", text):
            if match[1] not in SELF_NAMES or line.get("self_reference"):
                known.extend(resolve(match[1]))
        elif line.get("self_reference") and subject_id in visible:
            known.append(subject_id)
    known = list(dict.fromkeys(known))
    return list(dict.fromkeys([*ids, *known])), known, None


def _department_roster_update(local, match, directory):
    ids = directory.get("department_employee_ids")
    visible = {
        person["id"]
        for person in directory["items"]
        if person["department_id"] == directory["department_id"]
    }
    if (
        not isinstance(ids, list)
        or any(not isinstance(pid, str) or not pid for pid in ids)
        or not set(ids) <= visible
        or len(set(ids)) != len(ids)
    ):
        issue = "unavailable"
    elif len(ids) != number(match["count"]) or len(ids) != local.get("quantity") or not ids:
        issue = "count_mismatch"
    else:
        local.update(assignee_ids=list(ids), last_assignee_id=None)
        local.pop("department_roster_issue", None)
        local.pop("assignees_unmatched", None)
        return local
    local.update(department_roster_issue=issue, assignees_unmatched=True)
    return local


def _line_update(text, prior, directory, subject_id, *, bare_roster=False):
    slots = [text] if bare_roster else list(_explicit_recipient_slots(text))
    has_group = any(_DEPARTMENT_ROSTER.search(raw) for raw in slots)
    quantity_text = _DEPARTMENT_ROSTER.sub(" ", text) if has_group else text
    parse_base = prior
    if prior and prior.get("quantity") is None and _BARE_QUANTITY.fullmatch(text):
        parse_base = {**prior, "quantity_pending": True}
    parsed = (
        prior
        if bare_roster
        else requirement_update(
            _normalize_distributive_purchase(quantity_text), parse_base, started=True
        )
    )
    local = {**prior, **{key: parsed[key] for key in _LINE_FIELDS if key in parsed}}
    if (
        prior.get("quantity")
        and _ADD_QUANTITY.search(quantity_text)
        and not _ROSTER_SET.search(text)
        and not parsed.get("quantity_pending")
        and parsed.get("quantity") is not None
    ):
        total = prior["quantity"] + parsed["quantity"]
        local.update(
            quantity=total if total <= 10 else None,
            quantity_pending=total > 10,
            topup="none",
            topup_limit=None,
        )
    if _REVOKE_TOPUP.search(text):
        local.update(reuse=reuse_with_preference(local), topup="none", topup_limit=None)
    _sync_reuse_mode(local)
    if local.get("topup") == "fixed" and not 1 <= (local.get("topup_limit") or 0) <= 10:
        local.update(topup="none", topup_limit=None)
    if has_group:
        if len(slots) == 1 and (group := _DEPARTMENT_ROSTER.fullmatch(slots[0])):
            return _department_roster_update(local, group, directory)
        local["assignees_unmatched"] = True
        return local
    if not bare_roster:
        tokens, _ = _recipient_tokens(directory)
        for raw in slots:
            parts = _scoped_recipient_names(raw, tokens, directory["department_id"])
            if parts is None:
                local["assignees_unmatched"] = True
                return local
            known = [p for p in parts if p in tokens or re.fullmatch(_PRONOUN, p)]
            unspecified = any(_UNSPECIFIED_RECIPIENT.fullmatch(p) for p in parts)
            if unspecified or (known and len(parts) > len(known) and raw not in tokens):
                local["assignees_unmatched"] = True
                return local
    ids, named, unmatched = _roster(text, local, directory, subject_id, bare=bare_roster)
    if ids or "assignee_ids" in local:
        local["assignee_ids"] = ids
    if named:
        local["last_assignee_id"] = named[0] if len(named) == 1 else None
    # A trailing per-person allocation can confirm a separately stated total.
    if (
        named
        and len(slots) == 1
        and not bare_roster
        and not _ROSTER_EDIT.search(text)
        and (amounts := _post_allocation_amounts(quantity_text))
    ):
        total, each = amounts
        certain = total == each * len(named) and 1 <= total <= 10
        local.update(quantity=total if certain else None, quantity_pending=not certain)
    # Scale only an unambiguous per-person amount and only after the whole list resolves.
    if (
        len(named) > 1
        and len(slots) == 1
        and not bare_roster
        and not _ROSTER_EDIT.search(text)
        and not _ROSTER_SET.search(text)
        and not _ADD_QUANTITY.search(quantity_text)
        and _has_per_recipient_quantity(text)
        and not local.get("quantity_pending")
        and len(units := QUANTITY.findall(quantity_text)) == 1
        and local.get("quantity") == number(units[0])
    ):
        total = number(units[0]) * len(named)
        local.update(
            quantity=total if total <= 10 else None,
            quantity_pending=total > 10,
            topup="none",
            topup_limit=None,
        )
    if unmatched is not None or named:
        if not (unmatched or local.get("quantity") != len(ids)):
            local.pop("restore_assignees_pending", None)
        if unmatched:
            local["assignees_unmatched"] = True
        else:
            local.pop("assignees_unmatched", None)
            local.pop("department_roster_issue", None)
    return local


def _budget_fragment(clause):
    marker = _BUDGET.search(clause)
    if not marker:
        return False
    return bool(
        "预算" in clause
        or marker[0].strip() == "最多"
        or re.match(r"最多(?:花|付|用)|(?:金额|费用|支出|价格)", marker[0])
        or (not QUANTITY.search(clause) and not re.search(r"数量|席位数|人数", clause))
    )


def _action_part(clause):
    if purpose := _PURPOSE.search(clause):
        clause = clause[: purpose.start()]
    if _budget_fragment(clause):
        clause = clause[: _BUDGET.search(clause).start()]
    return clause.strip()


def _distributive_antecedent(clause, tokens):
    match = _DISTRIBUTIVE_ANTECEDENT.fullmatch(clause.strip())
    if not match:
        return None
    names = _RECIPIENT_JOIN.split(match["names"].strip())
    if (
        len(names) >= 2
        and len(names) == number(match["count"])
        and all(name in tokens for name in names)
        and len({tokens[name] for name in names}) == len(names)
    ):
        return "、".join(names)
    return None


def _explicit_recipient_slots(text, *, tokens=None):
    if is_spoken_roster_turn(text):
        if names := _spoken_roster_names(text):
            yield names
        return
    text = _SPOKEN_DEFER.sub("", text)
    group_end = None
    previous = None
    for match in re.finditer(r"[^，。；！？;!?]+[？?]?", text):
        chunk = match[0].strip()
        slots = [] if _question_cue(chunk) else list(_clause_recipient_slots(chunk))
        if (
            tokens is not None
            and len(slots) == 1
            and _DISTRIBUTIVE_REFERENCE.fullmatch(slots[0])
            and previous is not None
            and text[previous.end() : match.start()] == "，"
            and (roster := _distributive_antecedent(previous[0], tokens))
        ):
            slots = [roster]
        previous = match
        if (
            group_end is not None
            and text[group_end : match.start()] == "，"
            and not slots
            and _action_part(chunk) == chunk
            and not NEGATED.search(chunk)
            and (_EXPLICIT_RECIPIENT.fullmatch(chunk) or _ANNOTATED_RECIPIENT_ID.fullmatch(chunk))
        ):
            # A comma may separate names as well as instructions, e.g. “给本部门两位员工，张三”.
            yield chunk
            group_end = match.end()
        else:
            yield from slots
            group_end = (
                match.end() if any(_DEPARTMENT_ROSTER.search(raw) for raw in slots) else None
            )


def _normalize_distributive_purchase(action):
    # The shared negation grammar must not read the 别 in 分别采购 as a directive.
    def normalize(match):
        each = match["each"]
        return match[0].replace("分别", "各", 1) if each and each.endswith("分别") else match[0]

    return _OBJECT_BACKED_PURCHASE.sub(normalize, action)


def _allocation_fragments(action):
    """Bound each allocation marker before looking for a purchase verb in its own span."""
    markers = []
    for marker in _ALLOCATION_MARKER.finditer(action):
        if markers and marker[0] in {"为", "替", "帮"}:
            previous = markers[-1]
            between = action[previous.end() : marker.start()]
            # A soft marker inside a name (e.g. 王为民) isn't a new allocation.
            if not (
                _RECIPIENT_BRIDGE.search(between)["link"]
                or _OBJECT_BACKED_PURCHASE.search(between)
                or (_GIVE_LIST.fullmatch(previous[0]) and _DIRECT_ALLOCATION_OBJECT.search(between))
                or (previous[0] in {"帮", "替"} and between.strip() == "我")
            ):
                continue
        markers.append(marker)
    for index, marker in enumerate(markers):
        following = index + 1 < len(markers)
        end = markers[index + 1].start() if following else len(action)
        raw = action[marker.end() : end].strip()
        if following:
            raw = _RECIPIENT_BRIDGE.sub("", raw).rstrip()
        verb = _OBJECT_BACKED_PURCHASE.search(raw)
        direct = (
            _DIRECT_ALLOCATION_OBJECT.search(raw)
            if not verb and _GIVE_LIST.fullmatch(marker[0])
            else None
        )
        yield marker, raw, verb, direct


def _allocation_head(raw, boundary):
    head = raw[: boundary.start()].rstrip()
    each = boundary["each"]
    if each and (not head or _RECIPIENT_JOIN_TAIL.search(head)):
        # A quantifier cannot replace a missing beneficiary or an unfinished list.
        return raw[: boundary.end("each")].strip()
    return head


def _allocation_slots(action):
    """Extract literal names before consulting any directory."""
    for marker, raw, verb, direct in _allocation_fragments(action):
        if re.search(r"(?:不要|别|不再)\s*$", action[: marker.start()]):
            continue
        if verb:
            raw = _allocation_head(raw, verb)
            if marker[0] in {"帮", "替"} and raw == "我":
                # “帮我采购” asks for help, not necessarily a seat for the speaker.
                continue
        elif draft := re.fullmatch(r"(.+?)\s*(?:草拟|起草)(?:\s*采购(?:草稿|申请|单)?)?", raw):
            raw = draft[1].strip()
            if raw == "我":
                continue
        elif not _GIVE_LIST.fullmatch(marker[0]) or _REQUESTER.match(raw):
            continue
        elif direct:
            raw = _allocation_head(raw, direct)
        if raw := _RECIPIENT_USE.sub("", raw).strip():
            yield raw


def _post_allocation_amounts(action):
    if len(QUANTITY.findall(action)) != 2:
        return None
    for marker, raw, _, direct in _allocation_fragments(action):
        if not direct or not direct["each"] or _allocation_head(raw, direct) == raw:
            continue
        totals = QUANTITY.findall(action[: marker.start()])
        if len(totals) == 1 and (each := QUANTITY.search(direct[0])):
            return number(totals[0]), number(each[1])
    return None


def _has_per_recipient_quantity(action):
    return any(
        (boundary := verb or direct) and boundary.start() > 0 and boundary["each"]
        for _, _, verb, direct in _allocation_fragments(action)
    )


def _negated_beneficiary_purchase(action):
    # A beneficiary list may sit between the negative directive and the purchase verb.
    # Use the same negation grammar for this position, regardless of the backed verb's spelling.
    return any(
        verb
        and marker[0] in {"给", "为", "替", "帮"}
        and NEGATED.search(action[: marker.end()] + "采购")
        for marker, _, verb, _ in _allocation_fragments(action)
    )


def _clause_recipient_slots(text):
    for clause in re.split(_ASCII_CLAUSE, text):
        action = _action_part(clause)
        if (
            not action
            or _question_cue(clause)
            or NEGATED.search(_normalize_distributive_purchase(action))
            or _negated_beneficiary_purchase(action)
        ):
            continue
        group = _DEPARTMENT_ROSTER.search(action)
        if match := (_ROSTER_SET.search(action) if group else _ROSTER_SET.match(action)):
            yield action[match.end() :].lstrip(" ：:")
            if not group:
                continue
            action = action[: match.start()].rstrip()
        yield from _allocation_slots(action)


def _mixed_department_scope_blocked(raw, tokens):
    if _DEPARTMENT_ROSTER.fullmatch(raw):
        return False
    rest = _DEPARTMENT_ROSTER.sub("、", raw)
    names = [name.strip(" ()（）") for name in _RECIPIENT_JOIN.split(rest)]
    return any(name and name not in tokens and not re.fullmatch(_PRONOUN, name) for name in names)


def _bare_department_roster(text):
    return (
        _DEPARTMENT_ROSTER.search(text)
        and re.fullmatch(r"[\w\s、，,/+()（）\-]+", text)
        and not QUANTITY.search(_DEPARTMENT_ROSTER.sub(" ", text))
        and not any(
            pattern.search(text)
            for pattern in (
                START,
                _GIVE_LIST,
                _ROSTER_SET,
                _ROSTER_EDIT,
                _PURPOSE,
                _BUDGET,
                NEGATED,
            )
        )
    )


def _clean_recipient(raw):
    return raw.strip(" \t\r\n，。；！!\"'“”‘’「」『』《》`")


def _scoped_recipient_names(raw, tokens, department_id):
    raw = _clean_recipient(raw)
    if raw in tokens or re.fullmatch(_PRONOUN, raw):
        return [raw]
    names = []
    for part in _RECIPIENT_JOIN.split(raw):
        name = _clean_recipient(part)
        if name in tokens:
            names.append(name)
            continue
        if qualified := _DEPT_RECIPIENT.fullmatch(name):
            if qualified["department"] not in {
                department_id,
                "本部门",
                "我们部门",
                "同部门",
                "我同部门",
            }:
                return None
            name = qualified["name"]
        if annotated := _ANNOTATED_RECIPIENT_ID.fullmatch(name):
            name = annotated[1]
        if name:
            names.append(_clean_recipient(name))
    return names


def _recipient_noise(raw):
    return bool(
        re.search(
            r"-seat$|^sku[-_]|许可|席位|工具|预算|用途|项目|流水线|构建|测试|系统|软件", raw, re.I
        )
    )


def _explicit_unknown_person(raw, tokens):
    return bool(
        raw
        and raw not in tokens
        and not re.fullmatch(_PRONOUN, raw)
        and not _UNSPECIFIED_RECIPIENT.fullmatch(raw)
        and not _recipient_noise(raw)
        and (
            _EXPLICIT_RECIPIENT.fullmatch(raw)
            or re.match(r"(?:外部|外包|供应商|客户|其他部门)", raw)
        )
    )


def recipient_scope_blocked(text, directory, *, bare=False):
    """Only the selectable directory can verify an explicit person, never a hidden lookup."""
    label = text.strip(" ，。；！!")
    if _bare_department_roster(label):
        tokens, _ = _recipient_tokens(directory)
        return _mixed_department_scope_blocked(label, tokens)
    tokens, _ = _recipient_tokens(directory)
    slots = list(_explicit_recipient_slots(text, tokens=tokens))
    if (
        bare
        and _BARE_ROSTER.fullmatch(label)
        and not QUANTITY.search(label)
        and _action_part(label) == label
    ):
        slots.append(label)
    for raw in slots:
        if _DEPARTMENT_ROSTER.search(raw):
            if _mixed_department_scope_blocked(raw, tokens):
                return True
            continue
        names = _scoped_recipient_names(raw, tokens, directory["department_id"])
        if names is None or any(
            _explicit_unknown_person(name, tokens) and not re.search(r"(?:部门|部|组|团队)$", name)
            for name in names
        ):
            return True
    return False


_REPORTED_ALLOCATION_SUBJECT = re.compile(
    r"(?:^|[，,。；;！!？?\n])\s*(同事|有人)\s*(?:提议|建议|说|主张|提出)"
)


def allocation_recipient_noise(utterance: str, directory: dict) -> frozenset[str]:
    """Return literal non-beneficiaries proved by this turn's allocation or report syntax."""
    tokens, _ = _recipient_tokens(directory)
    slots = list(_explicit_recipient_slots(utterance))
    if not slots or recipient_scope_blocked(utterance, directory):
        return frozenset()
    grounded = {
        raw
        for raw in slots
        if (names := _scoped_recipient_names(raw, tokens, directory["department_id"]))
        and all(name in tokens or name in _SELF_RECIPIENTS for name in names)
    }
    if not grounded:
        return frozenset()

    noise = set(_REPORTED_ALLOCATION_SUBJECT.findall(utterance))
    for clause in _CLAUSES.split(utterance):
        for _, raw, verb, direct in _allocation_fragments(_action_part(clause)):
            if (boundary := verb or direct) and (each := boundary["each"]):
                head = _RECIPIENT_USE.sub("", _allocation_head(raw, boundary)).strip()
                if head in grounded:
                    noise.add(each)
                    noise.update(re.findall(r"每人|各自|各|分别", each))
    return frozenset(
        word for word in noise if word not in tokens and not any(word in raw for raw in slots)
    )


_SELF_BENEFICIARY = r"(?:我自己|我本人|自己|本人)"
_SELF_USE = r"(?:我自用|我自己(?:使)?用|由我(?:本人)?使用|自购)"
_SELF_GIVE = rf"(?:给|为|替|帮)\s*{_SELF_BENEFICIARY}"
_SELF_GIVE_USE = rf"{_SELF_GIVE}(?:\s*(?:来)?(?:使)?用)?"
_SELF_USE_SUPPLEMENT = (
    r"给\s*我\s*(?:来)?(?:使)?用|使用人\s*(?:是|为|[：:])?\s*我(?:本人|自己)?|"
    r"(?:(?:供|留给)?自己|本人)(?:使)?用"
)
_SELF_ALLOCATION_ALIAS = re.compile(
    rf"(?:我|{_SELF_BENEFICIARY}|{_SELF_GIVE_USE}|{_SELF_USE}|{_SELF_USE_SUPPLEMENT})"
)
_SELF_ALLOCATION_SUFFIX = re.compile(
    rf"(?:就|只|仅)?\s*(?:(?:由)?我(?:本人)?使用|{_SELF_USE}|{_SELF_GIVE_USE}|{_SELF_USE_SUPPLEMENT})"
)
_SELF_BUDGET_AMOUNT = rf"\s*(?:本次|我的)?\s*预算(?:上限)?\s*(?:为|是|[：:])?\s*{MONEY.pattern}\s*"
_SELF_BUDGET_ONLY = re.compile(_SELF_BUDGET_AMOUNT)
_SELF_BUDGET_PREFIX = re.compile(
    _SELF_BUDGET_AMOUNT + r"(?:并且|并|以及|同时|然后)\s*(?=(?:给|为|替|帮))"
)
_SELF_NEED = re.compile(
    rf"(?:请\s*)?我?\s*(?:需要|想要)\s*(?={_ALLOCATION_QUANTITY}|{_ALLOCATION_SKU})", re.I
)
_SELF_LINE_JOIN = re.compile(r"(?:以及|并且|同时|然后|和)\s*(?=(?:给|为|替|帮))")
_SELF_SKU = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]+-seat(?![A-Za-z0-9_-])", re.I)
_SHARED_SELF_OBJECT = re.compile(rf"[`\s]*(?:和|与|及|以及|、)\s*{_ALLOCATION_QUANTITY}[`\s]*")
_REFLEXIVE_BUYER = re.compile(r"(?:请\s*)?我(?:自己|本人)\s*")
_FIRST_PERSON_PURCHASE = re.compile(
    rf"我\s*(?:(?:想要|想|要|打算|计划|准备|需要)\s*)?"
    rf"(?:申请(?:采购)?|办理|购买|订购|采购|买|办)\s*(?:{_ALLOCATION_QUANTITY}\s*)?`?\s*"
)
_SELF_USE_OBJECT_SUFFIX = re.compile(rf"`?\s*(?:{_ALLOCATION_QUANTITY}\s*)?自用\s*")
_SELF_REPORT = re.compile(
    r"我听说|(?:他|她|同事|对方|别人|有人).{0,8}(?:建议|提议|说|要求|主张|提出)"
)
_SELF_METADATA = re.compile(r"经办人|备注|说明")


def _self_allocation_evidence(utterance):
    """Return separately the SKUs eligible for filling and for retaining a self token."""
    visible = _DIRECTIVE_QUOTE.sub(
        lambda m: m[0][1:-1] if _SELF_SKU.fullmatch(m[0][1:-1]) else " " * len(m[0]), utterance
    )
    repairable, stated, seen = set(), set(), set()
    previous_item, guarded = None, False
    for clause in _DIRECTIVE_CLAUSE.finditer(visible):
        body, punctuation = clause.groups()
        linked = punctuation in {"，", ","}
        parts = _SELF_LINE_JOIN.split(body)
        if not all(_SELF_SKU.search(part) for part in parts):
            parts = [body]
        inherited_guard = guarded
        guarded = linked and bool(_question_cue(body + punctuation) or _SELF_REPORT.search(body))
        if (
            inherited_guard
            or guarded
            or _question_cue(body + punctuation)
            or _SELF_REPORT.search(body)
        ):
            previous_item = None
            continue
        for part in parts:
            # Only a completed leading budget slot can expose a connected new allocation.
            budget = _SELF_BUDGET_PREFIX.match(part)
            action = _action_part(part[budget.end() :] if budget else part)
            if not action and linked and _SELF_BUDGET_ONLY.fullmatch(part):
                # A comma-linked metadata-only clause does not introduce a new beneficiary.
                continue
            if metadata := _SELF_METADATA.search(action):
                action = action[: metadata.start()].strip()
            if (
                not action
                or NEGATED.search(_normalize_distributive_purchase(action))
                or _negated_beneficiary_purchase(action)
                or re.search(r"不要|不想|不打算|并非|不是|(?<!分)别", action)
            ):
                previous_item = None
                continue
            skus = list(_SELF_SKU.finditer(action))
            if not skus and previous_item and _SELF_ALLOCATION_SUFFIX.fullmatch(action):
                repairable.add(previous_item)
                stated.add(previous_item)
            previous_item = None
            if not skus or any(
                not _SHARED_SELF_OBJECT.fullmatch(action, left.end(), right.start())
                for left, right in pairwise(skus)
            ):
                continue
            items = [sku[0].casefold() for sku in skus]
            repeated = seen.intersection(items)
            repairable.difference_update(repeated)
            stated.difference_update(repeated)
            seen.update(items)
            if repeated or len(set(items)) != len(items):
                continue
            end = skus[-1].end()
            after = bool(_SELF_ALLOCATION_SUFFIX.fullmatch(action[end:].lstrip("` \t")))
            prefix = action[:end] if after else action
            slots = [
                name for raw in _allocation_slots(prefix) for name in _RECIPIENT_JOIN.split(raw)
            ]
            self_slots = [name for name in slots if re.fullmatch(rf"{_SELF_BENEFICIARY}|我", name)]
            purchase = _OBJECT_BACKED_PURCHASE.search(prefix)
            if not (
                purchase
                or slots
                or re.search(r"(?:^|\s)自购", prefix)
                or (after and _SELF_NEED.match(prefix))
            ):
                continue
            reflexive = purchase and _REFLEXIVE_BUYER.fullmatch(prefix, 0, purchase.start())
            explicit_use = after or re.match(rf"(?:请\s*)?{_SELF_USE}", prefix)
            # A bare 自用 is not an adjacent allocation supplement. It needs a
            # direct first-person purchase and one SKU in the very same clause.
            own_purchase = (
                not metadata
                and len(items) == 1
                and _FIRST_PERSON_PURCHASE.fullmatch(action, 0, skus[0].start())
                and _SELF_USE_OBJECT_SUFFIX.fullmatch(action, end)
            )
            if self_slots or (not slots and (reflexive or explicit_use or own_purchase)):
                stated.update(items)
                if len(items) == 1 and len(self_slots) == len(slots):
                    repairable.add(items[0])
            elif not slots and len(items) == 1 and linked:
                previous_item = items[0]
    return frozenset(repairable), frozenset(stated)


def resolve_interpreted_recipients(recipients, directory, subject_id) -> tuple[list[str], bool]:
    """Resolve interpreter-extracted recipients strictly against caller's visible directory."""
    if not recipients:
        return [], False
    tokens, _ = _recipient_tokens(directory)
    visible = {
        p["id"] for p in directory["items"] if p["department_id"] == directory["department_id"]
    }
    resolved: list[str] = []
    for entry in recipients:
        raw = entry.strip(" \t\r\n，。；！!\"'“”‘’") if isinstance(entry, str) else ""
        if not raw:
            continue
        if _DEPARTMENT_ROSTER.search(raw):
            if _mixed_department_scope_blocked(raw, tokens):
                return [], True
            continue
        if _UNSPECIFIED_RECIPIENT.fullmatch(raw) or re.search(r"(?:部门|部|组|团队)$", raw):
            continue
        department = None
        if qualified := _DEPT_RECIPIENT.fullmatch(raw):
            department, raw = qualified["department"], qualified["name"]
            if department not in {
                directory["department_id"],
                "本部门",
                "我们部门",
                "同部门",
                "我同部门",
            }:
                return [], True
        if annotated := _ANNOTATED_RECIPIENT_ID.fullmatch(raw):
            raw = annotated[1]
        parts = [raw] if raw in tokens or raw in SELF_NAMES else _RECIPIENT_JOIN.split(raw)
        for part in parts:
            part = part.strip()
            if not part:
                continue
            if part in SELF_NAMES:
                if subject_id not in visible:
                    return [], True
                resolved.append(subject_id)
            elif part in tokens:
                resolved.append(tokens[part])
            elif (
                re.fullmatch(_PRONOUN, part)
                or _UNSPECIFIED_RECIPIENT.fullmatch(part)
                or _recipient_noise(part)
            ):
                continue
            elif _explicit_unknown_person(part, tokens):
                return [], True
    return list(dict.fromkeys(resolved)), False


def merge_interpreted_procurement(
    state: dict,
    prior: dict,
    interpreted,
    *,
    text: str,
    catalog: list[dict],
    resolved_assignees: list[str],
) -> dict:
    """Deterministically merge schema-validated, catalog-checked interpreter slots onto state."""
    state = dict(state or {})
    if state.get("intent") == "withdrawn" or revocation_kind(text) or is_procurement_question(text):
        return state
    if state.get("intent") not in {"start", "conditional"}:
        state["intent"] = "start"
    valid_skus = {item["item_id"] for item in catalog if item.get("item_id")}
    interp_item = (
        interpreted.item_id if interpreted.item_id and interpreted.item_id in valid_skus else None
    )
    lines = _load_lines(state)
    prior_lines = _load_lines(prior or {})
    active = state.get("active_item_id")
    target = None
    if interp_item:
        if interp_item in lines:
            target = interp_item
        elif None in lines:
            previous = list(lines.items())
            lines.clear()
            lines.update((interp_item if k is None else k, v) for k, v in previous)
            target = interp_item
        elif not lines:
            lines[interp_item] = {}
            target = interp_item
        elif (
            active in lines
            and active != interp_item
            and (_REPLACE_SKU.search(text) or re.search(r"换成|换为|改为|改买|改用|替换", text))
        ):
            lines = {
                interp_item if k == active else k: (
                    {**v, "topup": "none", "topup_limit": None} if k == active else v
                )
                for k, v in lines.items()
            }
            target = interp_item
        elif len(lines) < _MAX_LINES:
            lines[interp_item] = {}
            target = interp_item
        else:
            return state
    else:
        if _APPEND.search(text):
            return state
        if active in lines:
            target = active
        elif len(lines) == 1:
            target = next(iter(lines))
        elif None in lines:
            target = None
        elif (
            interpreted.quantity is not None
            or resolved_assignees
            or interpreted.prefer_reuse is True
        ):
            lines[None] = {}
            target = None

    if target in lines:
        line = dict(lines[target])
        prior_line = prior_lines.get(target) or {}
        if interpreted.quantity is not None and not FUZZY.search(text):
            old_qty = prior_line.get("quantity")
            if line.get("quantity") is None or line.get("quantity") == old_qty:
                if 1 <= interpreted.quantity <= 10:
                    if old_qty is not None and interpreted.quantity != old_qty:
                        line.update(topup="none", topup_limit=None)
                    line["quantity"] = interpreted.quantity
                    line["quantity_pending"] = False
                else:
                    line["quantity"] = None
                    line["quantity_pending"] = True
        if (
            resolved_assignees
            and not line.get("assignees_unmatched")
            and not line.get("department_roster_issue")
            and not _ROSTER_EDIT.search(text)
            and not has_department_roster_request(text)
        ):
            if _ROSTER_SET.search(text) or not line.get("assignee_ids"):
                line["assignee_ids"] = list(dict.fromkeys(resolved_assignees))
            else:
                line["assignee_ids"] = list(
                    dict.fromkeys([*(line.get("assignee_ids") or []), *resolved_assignees])
                )
            line.pop("assignees_unmatched", None)
            line.pop("department_roster_issue", None)
        if interpreted.prefer_reuse is True and line.get("reuse") in (None, False, "none"):
            line["reuse"] = reuse_with_preference(line)
            line.setdefault("topup", "none")
        lines[target] = line
        if target is not None:
            state["active_item_id"] = target

    if interpreted.purpose and (
        not state.get("purpose") or state.get("purpose") == (prior or {}).get("purpose")
    ):
        state["purpose"] = interpreted.purpose[:200]
    if interpreted.budget_cents is not None and (
        state.get("budget_pending")
        or state.get("budget_cents") is None
        or state.get("budget_cents") == (prior or {}).get("budget_cents")
    ):
        state["budget_cents"] = interpreted.budget_cents
        state["budget_pending"] = False

    _project_lines(state, lines)
    _pending_purpose(state, lines)
    return state


_PURPOSE_VALUE_MARKERS = re.compile(r"^(?:(?:用于|用来)\s*)+")


def _purpose_value(clause, match):
    purpose = _PURPOSE_VALUE_MARKERS.sub("", clause[match.end() :].strip()).strip()
    if len(purpose) >= 2 and _PURPOSE_QUOTES.get(purpose[0]) == purpose[-1]:
        purpose = purpose[1:-1].strip()
    return purpose


_PURPOSE_NONASSERTION = re.compile(
    r"什么|啥|哪(?:个|种|些)|是否|能否|可否|待定|未填|未定|暂无|不详|未知|无$|"
    r"(?:暂时|暂|先)?不(?:说|填|提供|透露|用于|用来)|不是|并非|稍后补充|以后再说|一下$"
)
_PURPOSE_QUESTION = re.compile(r"请问|想问|(?:吗|么|呢)\s*$")


_SELF_USE_ONLY_PURPOSE = re.compile(
    r"我?自用|(?:由我(?:本人)?|(?:(?:给|为|供|留给)\s*)?我?自己|我?本人|个人|给我)\s*(?:使)?用"
)


def is_self_use_only_purpose(value: str) -> bool:
    """Recognize a beneficiary-only value, not a description of business use."""
    value = _PURPOSE_VALUE_MARKERS.sub("", value.strip().rstrip("。！!；;").rstrip())
    if len(value) >= 2 and _PURPOSE_QUOTES.get(value[0]) == value[-1]:
        value = value[1:-1].strip().rstrip("。！!；;").rstrip()
        value = _PURPOSE_VALUE_MARKERS.sub("", value)
    return bool(_SELF_USE_ONLY_PURPOSE.fullmatch(value))


def explicit_purpose(text: str) -> str | None:
    """Return the last explicit, affirmative purpose in the current text."""
    if match := re.fullmatch(
        rf"\s*(?:请|麻烦)?\s*{_PURPOSE_REPLACE_FALLBACK}\s*([^，,。；;！？!?]+)[。！!]?", text
    ):
        value = match[1].strip().removesuffix("吧").strip()
        if (
            value
            and not _PURPOSE_NONASSERTION.match(value)
            and not _PURPOSE_QUESTION.search(value)
        ):
            return value[:200] if not is_self_use_only_purpose(value) else None
    parts = re.split(rf"({_CLAUSES.pattern})", text)
    purpose = None
    for clause, separator in zip(parts[::2], [*parts[1::2], ""], strict=True):
        if separator in {"？", "?"} or _PURPOSE_QUESTION.search(clause):
            continue
        if not (match := _PURPOSE.search(clause)):
            continue
        prefix = clause[: match.start()]
        if (
            _NON_DIRECTIVE_PREFIX.search(prefix)
            or _NEGATED_EDIT.search(prefix)
            or re.search(r"(?:不能|不应(?:该)?|不允许|禁止|能否|是否)\s*$", prefix)
        ):
            continue
        candidate = _purpose_value(clause, match)
        if (
            candidate
            and not _PURPOSE_NONASSERTION.match(candidate)
            and not is_self_use_only_purpose(candidate)
        ):
            purpose = candidate[:200]
    return purpose


def _shared_update(state, text, action):
    shared = requirement_update(action, state, started=True)
    for key in ("intent", "deferred_assignment"):
        if key in shared:
            state[key] = shared[key]
    if _SPOKEN_DEFER.search(text) and shared.get("purpose"):
        state["purpose"] = shared["purpose"]
    if re.search(rf"{_PURPOSE_REPLACE}|{_PURPOSE_REPLACE_FALLBACK}", text) and (
        replacement := explicit_purpose(text)
    ):
        state["purpose"] = replacement
    for clause in _CLAUSES.split(text):
        match = _PURPOSE.search(clause)
        budget_text = clause[: match.start()] if match else clause
        if _budget_fragment(budget_text):
            has_budget, cents = budget_cents(budget_text)
            if has_budget:
                state.update(budget_cents=cents, budget_pending=cents is None)
        if re.search(_PURPOSE_REPLACE, clause):
            if purpose := explicit_purpose(clause):
                state["purpose"] = purpose
        elif match and (purpose := _purpose_value(clause, match)):
            state["purpose"] = purpose[:500]
    normalized = text.strip(" ，。；！")
    raw = re.sub(r"^(?:改[成为]|调整为|上限)\s*", "", normalized)
    if (state.get("budget_pending") or raw != normalized) and MONEY.fullmatch(raw):
        _, cents = budget_cents("预算 " + raw)
        state.update(budget_cents=cents, budget_pending=cents is None)


def _replace_sku(text, mentions, lines, active):
    for start, _, target in mentions:
        prefix = text[:start].rsplit("，", 1)[-1]
        if not _REPLACE_SKU.search(prefix) or _NEGATED_EDIT.search(prefix) or target in lines:
            continue
        before = {item_id for _, end, item_id in mentions if end <= start and item_id in lines}
        source = next(iter(before)) if len(before) == 1 else active if not before else None
        if source is None or source not in lines:
            continue
        return {
            target if key == source else key: (
                {
                    **line,
                    "reuse": line.get("reuse")
                    if line.get("reuse") in {"required", "preferred"}
                    else None,
                    "topup": "none",
                    "topup_limit": None,
                }
                if key == source
                else line
            )
            for key, line in lines.items()
        }, target
    return lines, active


def _select_line(clause, matches, lines, active, *, allow_append):
    if len(matches) > 1:
        return False, active
    if matches:
        item_id = matches[0]
        if item_id in lines:
            return True, item_id
        if None in lines:
            previous = list(lines.items())
            lines.clear()
            lines.update((item_id if key is None else key, line) for key, line in previous)
        elif len(lines) < _MAX_LINES and (not lines or allow_append or _APPEND.search(clause)):
            lines[item_id] = {}
        else:
            return False, active
        return True, item_id
    if match := _ORDINAL.search(clause):
        index = number(match[1]) - 1
        return (True, list(lines)[index]) if 0 <= index < len(lines) else (False, active)
    if re.search(r"另一(?:项|行|款|个商品)", clause) and len(lines) == 2 and active in lines:
        return True, next(item for item in lines if item != active)
    if _UNSPECIFIED_APPEND.search(clause):
        if None not in lines and len(lines) == _MAX_LINES:
            return False, active
        lines.setdefault(None, {})
        return True, None
    waiting = [item for item, line in lines.items() if line.get("quantity_pending")]
    if len(waiting) == 1 and _BARE_QUANTITY.fullmatch(clause):
        return True, waiting[0]
    return len(lines) <= 1 or active in lines, active


def _bare_purpose(text, mentions, directory):
    _, tokens = _recipient_tokens(directory)
    return (
        not mentions
        and not FILL.search(text)
        and not PREFER_REUSE.search(text)
        and not _ROSTER_EDIT.search(text)
        and not _ROSTER_SET.search(text)
        and not re.search(tokens, text)
        and not re.search(r"用途|预算|[改换][成为]|要买|采购申请|只复用|名单|席位数|取消采购", text)
        and not QUANTITY.search(text)
        and not MONEY.search(text)
        and not re.fullmatch(rf"\s*(?:{NUMBER}|好的?|是|行|可以|确定|知道了)\s*", text)
    )


def _pending_purpose(state, lines):
    if any(line.get("assignees_unmatched") for line in lines.values()) and not state.get("ask"):
        state["pending_question"] = "assignees_unmatched"
    elif None in lines and not state.get("ask"):
        state["pending_question"] = "item"
    elif (
        len(lines) == 1
        and not state.get("ask")
        and not state.get("deferred_assignment")
        and any(
            line.get("quantity") and len(line["assignee_ids"]) < line["quantity"]
            for line in lines.values()
        )
    ):
        state["pending_question"] = "assignees"
    elif (
        not state.get("purpose")
        and not state.get("ask")
        and lines
        and all(
            item_id
            and line.get("quantity")
            and (state.get("deferred_assignment") or len(line["assignee_ids"]) == line["quantity"])
            for item_id, line in lines.items()
        )
    ):
        state["pending_question"] = "purpose"
    elif state.get("pending_question") in {"purpose", "item", "assignees", "assignees_unmatched"}:
        state.pop("pending_question")


def _apply_spoken_roster(text, state, lines, directory):
    if len(lines) != 1 or None in lines:
        return state
    item_id, line = next(iter(lines.items()))
    tokens, _ = _recipient_tokens(directory)
    raw = _spoken_roster_names(text)
    names = _scoped_recipient_names(raw, tokens, directory["department_id"]) if raw else None
    ids = (
        [tokens[name] for name in names] if names and all(name in tokens for name in names) else []
    )
    if not (ids and len(set(ids)) == len(ids) <= (line.get("quantity") or 0)):
        line["assignees_unmatched"] = True
    else:
        line.update(assignee_ids=ids, last_assignee_id=ids[0] if len(ids) == 1 else None)
        line.pop("assignees_unmatched", None)
        line.pop("department_roster_issue", None)
        if len(ids) == line["quantity"]:
            line.pop("restore_assignees_pending", None)
    state["active_item_id"] = item_id
    _project_lines(state, lines)
    _pending_purpose(state, lines)
    return state


def apply_procurement_turn(
    text, previous, *, catalog, directory, subject_id, started=False
) -> dict:
    """Return new requirement state; call only for unsubmitted ordinary procurement turns."""
    text = text.strip()
    state = dict(previous or {})
    if not text or (state.get("draft") or {}).get("revision_of"):
        return state
    revoked = revocation_kind(text)
    if revoked == "purchase":
        if (
            started
            or state.get(RESTORED)
            or state.get("intent")
            or state.get("draft")
            or _load_lines(state)
        ):
            state["intent"] = "withdrawn"
            if state.get("topup") in {"fixed", "fill"}:
                state.update(topup="none", topup_limit=None)
            if state.get("lines"):
                state["lines"] = [
                    {**line, "topup": "none", "topup_limit": None} for line in state["lines"]
                ]
            if state.get("pending_line"):
                state["pending_line"] = {
                    **state["pending_line"],
                    "topup": "none",
                    "topup_limit": None,
                }
            state["ask"] = requirement_ask(state)
            state.pop("pending_question", None)
        return state
    if _question_cue(text):
        if not revoked:
            return state
        text = "；".join(_directive_parts(text, _REVOKE_TOPUP))
    if _DEPARTMENT_ROSTER.search(text) and recipient_scope_blocked(text, directory):
        return state
    action = "，".join(
        part
        for clause in _CLAUSES.split(text)
        if (part := _action_part(clause)) and not _negated_beneficiary_purchase(part)
    )
    new_order = re.match(r"^(?:请\s*)?(?:新建|创建)", action) and is_draft_request(action)
    if new_order and any(key != "item_id" for key in state):
        return state
    explicit = (
        new_order
        or _RESUME.search(action)
        or CONDITIONAL.search(action)
        or NAMED_PURCHASE_APPLICATION.search(action)
        or (
            START.search(
                "，".join(
                    part
                    for part in action.split("，")
                    if not NEGATED.search(_normalize_distributive_purchase(part))
                )
            )
        )
    )
    if state.get("intent") == "withdrawn":
        if not explicit or NEGATED.search(_normalize_distributive_purchase(text)):
            return state
        state["intent"] = "start"
    elif not (started or state or explicit):
        return state

    lines = _load_lines(state)
    if is_spoken_roster_turn(text):
        return _apply_spoken_roster(text, state, lines, directory)
    mentions = list(_mentions(text, catalog))
    bare = text.strip(" ，。；！!")
    bare_department = _bare_department_roster(bare)
    if (
        state.get("pending_question") in {"assignees", "assignees_unmatched"}
        and len(lines) == 1
        and None not in lines
        and not mentions
        and (bare_department or (_BARE_ROSTER.fullmatch(bare) and not QUANTITY.search(bare)))
        and not any(
            pattern.search(bare)
            for pattern in (
                START,
                _RESUME,
                FILL,
                PREFER_REUSE,
                _PURPOSE,
                _BUDGET,
                _ROSTER_EDIT,
                _ROSTER_SET,
                _GIVE_LIST,
                NEGATED,
            )
        )
    ):
        item_id, prior = next(iter(lines.items()))
        lines[item_id] = _line_update(bare, prior, directory, subject_id, bare_roster=True)
        _project_lines(state, lines)
        _pending_purpose(state, lines)
        return state
    if bare_department:
        return state
    if (
        state.get("pending_question") == "purpose"
        or (state.get("ask") or {}).get("type") == "purpose"
    ) and _bare_purpose(text, mentions, directory):
        state["purpose"] = text.strip(" ，。；！")[:500]
    _shared_update(state, text, action)
    if _RESUME.search(action):
        state.setdefault("intent", "start")
    if draft := _ordinary_draft(state):
        state.setdefault("purpose", draft.get("purpose", ""))

    active = state.get("active_item_id")
    if len(lines) == 1:
        active = next(iter(lines))
    lines, active = _replace_sku(action, list(_mentions(action, catalog)), lines, active)
    cold_order = not any(item_id is not None for item_id in lines)
    appended = False
    selected_this_turn = False
    text = _SPOKEN_DEFER.sub("", text) if state.get("deferred_assignment") else text
    for clause in _product_clauses(text, catalog):
        clause = _action_part(clause)
        if not clause or _NEGATED_EDIT.search(clause):
            continue
        matches = list(dict.fromkeys(item for _, _, item in _mentions(clause, catalog)))
        if (
            NEGATED.search(_normalize_distributive_purchase(clause))
            or _negated_beneficiary_purchase(clause)
        ) and not (_REVOKE_TOPUP.search(clause) or NO_NEW_PURCHASE.search(clause)):
            continue
        parallel = QUANTITY.search(clause) and (
            cold_order or START.search(clause) or clause.startswith(("以及", "和", "及"))
        )
        selected, target = _select_line(
            clause, matches, lines, active, allow_append=appended or parallel
        )
        addressed = bool(matches or _ORDINAL.search(clause) or target != active)
        if addressed:
            selected_this_turn = selected
        if not selected:
            continue
        if len(lines) > 1 and not selected_this_turn and has_department_roster_request(clause):
            continue
        active = target
        appended = not matches and bool(_APPEND.search(clause))
        local = _line_update(clause, lines.get(active, {}), directory, subject_id)
        if local or active in lines:
            lines[active] = local
    if active in lines:
        state["active_item_id"] = active
    _project_lines(state, lines)
    _pending_purpose(state, lines)
    return state
