"""Deterministic planning and draft reduction for untrusted procurement proposals."""

import re
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Literal

from core.assistant.procurement_dialogue import is_self_use_only_purpose, revocation_kind
from core.assistant.procurement_goal import NUMBER, PREDICATES, RESTORED, UNITS, catalog_matches
from core.assistant.procurement_interpreter import (
    AddLineOp,
    AskInquiryOp,
    ConversationalOp,
    DomainOp,
    RemoveLineOp,
    RequestQuoteOp,
    RouteOtherBusinessOp,
    SetDraftMetaOp,
    TurnProposal,
    UpdateLineOp,
    WithdrawProcurementOp,
)
from core.assistant.restore_rules import assign_line_ids

_WRITE_ORDER = (
    SetDraftMetaOp,
    RemoveLineOp,
    UpdateLineOp,
    AddLineOp,
    WithdrawProcurementOp,
    RequestQuoteOp,
)
_IRREVERSIBLE = (WithdrawProcurementOp, RequestQuoteOp)
_REUSE_FIELDS = ("reuse_mode", "shortfall_policy", "topup_limit")

_QUANTITY_VERB = (
    r"(?:改[为成到]?|修改[为成到]|调[为成到]|调整[为成到]?|(?:变更|更新)[为成到]?|"
    r"变[为成]|(?:增|增加|扩|扩充)[为成到至]|加[为成到]?|增加|减[到至]|减少[到至]?)"
)
_QUANTITY_VALUE = rf"(?:{NUMBER})\s*(?:个\s*席位|席位|{UNITS})(?![A-Za-z0-9_-])"
_RECIPIENT_SLOT = r"(?:使用人(?:员)?|接收人|人员|名单|分配对象)"
_RECIPIENT_VALUE = r"[\w(（][\w ·()（）/+-]{0,63}"
_REMOVE_LINE = r"(?:删掉|删除|删去|删了|去除|移除|去掉|撤掉|取消|删)"
_ACTION_LEAD = (
    r"(?:(?>请(?:帮我)?|麻烦(?:帮我)?|我(?:想要|想|要|希望|(?=\s*(?:既|把|将)))|"
    r"既(?:要求|需要|要)?|帮我|给我|"
    r"要求|需要|希望|想要|想|要|同步|一起|一方面|另一方面|先是|把|将|再|也|还|先|"
    r"顺便|同时|一并|直接)\s*+)*"
)
_LINE_DESCRIPTORS = (
    r"(?:(?:原有|已有|现有|当前|原来|原本|之前|刚才|上述|同一(?:条|行)?|"
    r"那条|这条|该条|这笔|那个|这个|该)\s*(?:的\s*)?)*"
)
_LINE_ASSIGNEE = r"(?:(?:给|为|替)\s*)?[A-Za-z0-9_-]{1,24}\s*的\s*"
_LINE_PREFIX = rf"(?:{_LINE_DESCRIPTORS}(?:{_LINE_ASSIGNEE})?|{_LINE_ASSIGNEE}{_LINE_DESCRIPTORS})"
_ACTION_LEAD_ONLY = re.compile(_ACTION_LEAD)
_LINE_LABELS = (
    "同一行",
    "原行",
    "同一条",
    "同一明细",
    "同一条明细",
    "该明细",
    "此明细",
    "这明细",
    "那明细",
    "这一记录",
    "该记录",
    "此记录",
    "这条记录",
    "那条记录",
    "该项",
    "此项",
    "这一行",
    "那一行",
    "该行",
    "此行",
    "这行",
    "那行",
    "这一明细",
    "这条明细",
    "这条需求",
    "那条明细",
    "该条明细",
    "此条明细",
    "这一条",
    "那一条",
    "这条",
    "那条",
    "该条",
    "这一项",
    "这项",
)
_LINE_PRONOUNS = (*_LINE_LABELS, "它")
_LINE_SUFFIX = r"(?:\s*的?\s*(?:" + "|".join((*_LINE_LABELS, "行", "明细", "记录", "需求")) + "))?"
_DELETE_TAIL = r"(?=\s*(?:(?:吧|好了|就行|即可|掉|一下|谢谢|麻烦了|可以了)\s*)*$)"
_EDIT_SENTENCE = re.compile(r"([^。；;！？!?\r\n]+)([。；;！？!?\r\n]|$)")
_EDIT_COMMA = re.compile(r"[，,、]")
_EDIT_JOIN = re.compile(
    r"(?:(?:但\s*)?(?:同时\s*)?又(?:\s*(?:要求|需要|想要|要|想))?|"
    r"并且|而且|然后|随后|接着|以及|另一方面|同时|并(?!非)|(?<!不)再|且)"
)
_EDIT_QUOTE = re.compile(
    r"“([^”]*)”|‘([^’]*)’|「([^」]*)」|『([^』]*)』|\"([^\"\n]*)\"|'([^'\n]*)'|`([^`\n]*)`"
)
_EDIT_REPORT = re.compile(
    r"(?:同事|对方|别人|有人|他们|她们).{0,12}(?:建议|提议|说|要求|主张)|(?:转述|引用)"
)
_EDIT_METADATA = re.compile(r"(?:用途|备注|说明文字|补充说明|描述)(?:是|为|写|[:：])|用于|用来")
_EDIT_QUESTION = re.compile(
    r"(?:吗|么)(?:\s*[吧呢])?$|如何|怎么|能否|能不能|可不可以|是否|请问|要不要|想不想|"
    rf"(?:可以|能)(?=\s*(?:把|将|{_QUANTITY_VERB}|{_REMOVE_LINE}))"
)
_EDIT_READ_LEAD = re.compile(r"(?:另外|顺便|另)?\s*(?:请问|也想问|想问一下|请查一下|另请说明)")
_EDIT_READ_TOPIC = re.compile(r"(?:政策|制度|审批|门槛|阈值|库存|可复用|可用席位|剩余席位)")
_EDIT_INQUIRY_WRITE = re.compile(rf"(?:把|将|{_REMOVE_LINE}|(?:改|调|增|加)\s*(?:为|成|到))")
_EDIT_NEGATION = re.compile(
    rf"{_ACTION_LEAD}(?:别|不要|不用|无需|不必|不得|不许|并非|不再|不想|不需要|先不)"
)
_CANCEL_WHOLE_ORDER = re.compile(rf"{_ACTION_LEAD}取消\s*(?:整单|本次采购){_DELETE_TAIL}")


def _line_edit_targets(lines, catalog):
    catalog_by_id = {row.get("item_id"): row for row in catalog}
    targets: dict[str, set[str]] = {}
    for index, line in enumerate(lines, 1):
        if not (line_id := line.get("line_id")):
            continue
        item_id = line.get("item_id")
        names = [line_id, item_id, f"第{index}行"]
        for row in (line, catalog_by_id.get(item_id, {})):
            for name in (row.get("name"), row.get("item_name")):
                if name:
                    names.extend((name, name.removesuffix("席位")))
            names.extend(row.get("aliases") or ())
        if len(lines) == 1:
            names.extend(_LINE_PRONOUNS)
        for name in names:
            if name:
                targets.setdefault(name.casefold(), set()).add(line_id)
    return targets


def _edit_phrases(sentence, *, question):
    clauses = _EDIT_COMMA.split(sentence)
    for index, clause in enumerate(clauses):
        # A read may follow an imperative without a comma: split only at an explicit read lead.
        for lead in _EDIT_READ_LEAD.finditer(clause):
            tail = clause[lead.end() :]
            if _EDIT_READ_TOPIC.search(tail) and not _EDIT_INQUIRY_WRITE.search(tail):
                yield clause[: lead.start()].strip(), False
                yield clause[lead.start() :].strip(), True
                break
        else:
            read = (
                _EDIT_READ_TOPIC.search(clause)
                and not _EDIT_INQUIRY_WRITE.search(clause)
                and (
                    (question and index == len(clauses) - 1)
                    or _EDIT_QUESTION.search(clause)
                    or re.search(r"查|问|多少|什么|有没有", clause)
                )
            )
            yield clause.strip(), bool(read)


@dataclass(frozen=True)
class _LineEditMatcher:
    update: re.Pattern[str]
    topic_update: re.Pattern[str]
    delete: re.Pattern[str]
    topic: re.Pattern[str]
    targets: Mapping[str, set[str]]

    def resolve(self, match, shared=None, *, topic=None):
        target = match["target"] or match.groupdict().get("post_target")
        if target is None:
            return topic or shared
        target = target.casefold()
        if topic is not None and target in _LINE_PRONOUNS:
            return topic
        if target == "它" and shared is not None:
            return shared
        line_ids = self.targets.get(target, ())
        return next(iter(line_ids)) if len(line_ids) == 1 else None

    def topic_line(self, phrase):
        if (match := self.topic.fullmatch(phrase)) and match["target"] not in _LINE_PRONOUNS:
            return self.resolve(match)
        return None


def _line_edit_matcher(targets):
    names = sorted(targets.keys() | set(_LINE_PRONOUNS), key=lambda name: (-len(name), name))
    aliases = "|".join(map(re.escape, names))

    def target(group):
        return rf"{_LINE_PREFIX}(?P<{group}>{aliases})(?![A-Za-z0-9_-]){_LINE_SUFFIX}"

    row = target("target")
    post = target("post_target")
    quantity_slot = r"(?:数量|席位数|席数)"
    quantity_change = (
        rf"(?:从\s*{_QUANTITY_VALUE}\s*(?:改|修改|调|调整)[为成到]|{_QUANTITY_VERB})"
        rf"\s*{_QUANTITY_VALUE}"
    )
    quantity = rf"(?:的?\s*{quantity_slot}\s*)?{quantity_change}"
    recipient = (
        rf"(?:(?:改[为成]?\s*给|换给|分配给)|的?\s*{_RECIPIENT_SLOT}\s*"
        rf"(?:从\s*{_RECIPIENT_VALUE}?\s*)?(?:改[为成]|调[为成]|调整为|换成))"
        rf"\s*{_RECIPIENT_VALUE}"
    )
    update = re.compile(
        rf"{_ACTION_LEAD}(?P<verb_before>修改|调整)?\s*{row}\s*"
        rf"(?(verb_before)(?:的?\s*{quantity_slot}\s*[为成]\s*{_QUANTITY_VALUE})|"
        rf"(?:{quantity}|{recipient}))",
        re.IGNORECASE,
    )
    whole = r"(?:整条|整行的?|整个)"
    delete = re.compile(
        rf"{_ACTION_LEAD}(?:{row}\s*(?:{whole}\s*)?{_REMOVE_LINE}|"
        rf"{_REMOVE_LINE}\s*(?:把\s*)?(?:{whole}\s*)?(?:{post})?){_DELETE_TAIL}",
        re.IGNORECASE,
    )
    topic = re.compile(rf"(?:针对\s*)?{row}", re.IGNORECASE)
    topic_update = re.compile(rf"{_ACTION_LEAD}(?:{quantity}|{recipient})", re.IGNORECASE)
    return _LineEditMatcher(update, topic_update, delete, topic, targets)


def explicit_line_edit_conflict(
    utterance: str,
    existing_lines: Sequence[Mapping[str, Any]],
    *,
    catalog: Sequence[Mapping[str, Any]] = (),
) -> tuple[str, ...] | None:
    """Identify definite edits and whole-line deletes of the same existing line."""
    targets = _line_edit_targets(existing_lines, catalog)
    if not targets or revocation_kind(utterance) == "purchase":
        return None

    matcher = _line_edit_matcher(targets)
    sole_line = existing_lines[0].get("line_id") if len(existing_lines) == 1 else None

    def mask_quote(match):
        content = next(group for group in match.groups() if group is not None).strip()
        return f" {content} " if content.casefold() in targets else " " * len(match[0])

    edits, removes = set(), set()
    for sentence in _EDIT_SENTENCE.finditer(_EDIT_QUOTE.sub(mask_quote, utterance)):
        text, boundary = sentence.groups()
        question = boundary in ("?", "？")
        phrases = [
            (phrase, read) for phrase, read in _edit_phrases(text, question=question) if phrase
        ]
        if question and not any(read for _, read in phrases):
            continue
        previous = topic = None
        can_bind_topic = True
        for phrase, read in phrases:
            if _EDIT_REPORT.search(phrase) or _EDIT_METADATA.match(phrase):
                break
            if read:
                previous = topic = None
                continue
            if _EDIT_QUESTION.search(phrase):
                # In particular, a standalone “请问，” governs the phrase that follows it.
                break
            if can_bind_topic:
                can_bind_topic = False
                if (topic := matcher.topic_line(phrase)) is not None:
                    continue
            shared = None
            for index, fragment in enumerate(_EDIT_JOIN.split(phrase)):
                fragment = fragment.strip()
                if not fragment or (index == 0 and _ACTION_LEAD_ONLY.fullmatch(fragment)):
                    continue
                if _EDIT_NEGATION.match(fragment):
                    shared = topic = None
                    break
                if _CANCEL_WHOLE_ORDER.match(fragment):
                    return None
                if match := matcher.update.match(fragment):
                    shared = matcher.resolve(match, shared, topic=topic)
                    if shared != topic:
                        topic = None
                    if shared is not None:
                        edits.add(shared)
                    continue
                if topic is not None and matcher.topic_update.match(fragment):
                    shared = topic
                    edits.add(topic)
                    continue
                if match := matcher.delete.match(fragment):
                    # A conjunction can bind an objectless command or “它” to one prior edit.
                    # Detached deictic labels (e.g. “这一行”) remain ambiguous in multi-line drafts.
                    object_name = match["target"] or match["post_target"]
                    coordinated = index > 0 or _EDIT_JOIN.match(phrase)
                    inherited = shared
                    if inherited is None and coordinated and object_name in (None, "它"):
                        inherited = previous
                    if object_name is None and inherited is None:
                        inherited = sole_line
                    removed = matcher.resolve(match, inherited, topic=topic)
                    if removed != topic:
                        topic = None
                    if removed is not None:
                        removes.add(removed)
                    shared = None
                    continue
                # Do not carry a target across an unrecognized fragment.
                shared = topic = None
                break
            previous = shared
    return tuple(sorted(edits & removes)) or None


# An unmatched clause invalidates the whole recovery, even if its target is clear.
_SINGLE_LINE_LEAD = r"(?:(?:请|麻烦|我只想|我要)\s*)?(?:(?:只|仅)(?:需|要)?\s*)?"
_SINGLE_LINE_DELETE = r"(?:删除|移除|去掉|删掉|去除|删去)"
_SINGLE_LINE_KEEP = r"(?:保留|保持|维持|照旧)"
_SINGLE_LINE_KEEP_LEAD = r"(?:(?:同时|继续)\s*)?"
_SINGLE_LINE_EXISTING = r"(?:(?:已有|原有|现有|当前)的?\s*)?"
_SINGLE_LINE_UNCHANGED = re.compile(r"\s*(?:原样|不变|原状|照旧)$")
_SINGLE_LINE_ACTIONS = (
    (True, re.compile(rf"{_SINGLE_LINE_LEAD}{_SINGLE_LINE_DELETE}\s*(.+)")),
    (True, re.compile(rf"{_SINGLE_LINE_LEAD}(?:把|将)\s*(.+?)\s*(?:{_SINGLE_LINE_DELETE}|删了)")),
    (False, re.compile(rf"{_SINGLE_LINE_LEAD}{_SINGLE_LINE_KEEP_LEAD}{_SINGLE_LINE_KEEP}\s*(.+)")),
    (
        False,
        re.compile(
            rf"{_SINGLE_LINE_LEAD}(.+?)\s*{_SINGLE_LINE_KEEP_LEAD}{_SINGLE_LINE_KEEP}"
            r"(?:\s*(?:原样|不变|原状))?"
        ),
    ),
)
_SINGLE_LINE_ANNOTATION = re.compile(
    r"\s*(?:（(?P<wide>[^()（）]+)）|\((?P<narrow>[^()（）]+)\))\s*$"
)
_SINGLE_LINE_PERSON_ROLE = r"(?:使用人(?:员)?|接收人)\s*(?:为|是|[:：])?\s*"
_SINGLE_LINE_ASSIGNEES = re.compile(rf"^{_SINGLE_LINE_PERSON_ROLE}")
_SINGLE_LINE_PERSON_JOIN = r"\s*(?:、|和|及|与)\s*"
_SINGLE_LINE_PERSON_ID = r"[A-Za-z0-9_-]{1,64}"
_SINGLE_LINE_PERSON_PREFIX = re.compile(
    rf"{_SINGLE_LINE_EXISTING}(?:(?:给|为)\s*|{_SINGLE_LINE_PERSON_ROLE})?"
    rf"(?P<people>{_SINGLE_LINE_PERSON_ID}(?:{_SINGLE_LINE_PERSON_JOIN}{_SINGLE_LINE_PERSON_ID})*)"
    r"\s*的\s*(?P<target>.+)"
)


def explicit_single_line_removal(
    utterance: str,
    lines: Sequence[Mapping[str, Any]],
    *,
    catalog: Sequence[Mapping[str, Any]] = (),
) -> RemoveLineOp | None:
    """Recover one unambiguous whole-line delete in an existing multi-line draft."""
    if len(lines) < 2 or re.search(r"[?？]", utterance):
        return None
    by_item: dict[str, list[Mapping[str, Any]]] = {}
    names: dict[str, set[str]] = {}
    for line in lines:
        if item_id := line.get("item_id"):
            by_item.setdefault(item_id, []).append(line)
            names.setdefault(item_id.casefold(), set()).add(item_id)
    for row in catalog:
        if item_id := row.get("item_id"):
            names.setdefault(item_id.casefold(), set()).add(item_id)
            if name := row.get("name"):
                names.setdefault(name.casefold(), set()).add(item_id)

    targets = []
    for name, items in names.items():
        word = re.escape(name)
        variants = [
            word,
            *(
                f"{re.escape(left)}{word}{re.escape(right)}"
                for left, right in zip("「『“‘\"'`", "」』”’\"'`", strict=True)
            ),
        ]
        alternatives = "|".join(variants)
        targets.append(
            (
                re.compile(
                    rf"{_SINGLE_LINE_EXISTING}(?:(?:这|那)(?:一条|一行|条)\s*)?"
                    rf"(?:{alternatives})"
                    r"(?:\s*的?\s*(?:(?:这|那|该)?一?[行条]|整行|采购行|申请行|明细))?"
                ),
                items,
            )
        )

    def item_matches(target):
        key = target.strip().casefold()
        return {item for pattern, items in targets if pattern.fullmatch(key) for item in items}

    def resolve(value):
        annotation = _SINGLE_LINE_ANNOTATION.search(value)
        target = value[: annotation.start()] if annotation else value
        # A named SKU followed by “的行” is an entire target, not a person's ID.
        matched_items = item_matches(target)
        assignees = None
        if not matched_items and (prefix := _SINGLE_LINE_PERSON_PREFIX.fullmatch(target.strip())):
            if annotation:
                return None
            assignees = set(re.split(_SINGLE_LINE_PERSON_JOIN, prefix["people"]))
            matched_items = item_matches(prefix["target"])
        if annotation:
            text = (annotation["wide"] or annotation["narrow"]).strip()
            assignees = set(
                re.split(_SINGLE_LINE_PERSON_JOIN, _SINGLE_LINE_ASSIGNEES.sub("", text))
            )
        if len(matched_items) != 1:
            return None
        matching_lines = by_item.get(next(iter(matched_items)), ())
        if len(matching_lines) != 1 or not matching_lines[0].get("line_id"):
            return None
        line = matching_lines[0]
        if assignees is not None and assignees != set(line.get("assignee_ids") or ()):
            return None
        return line

    removed = None
    kept = set()
    for part in re.split(r"[，,。；;！!\r\n]", utterance.strip().rstrip(".")):
        clause = part.strip()
        if not clause or clause in {"谢谢", "谢谢你", "好的", "麻烦了"}:
            continue
        matches = set()
        for delete, action in _SINGLE_LINE_ACTIONS:
            if match := action.fullmatch(clause):
                candidates = (
                    (match[1],) if delete else (match[1], _SINGLE_LINE_UNCHANGED.sub("", match[1]))
                )
                for candidate in candidates:
                    if line := resolve(candidate):
                        matches.add((delete, line["line_id"], line["item_id"]))
        if len(matches) != 1:
            return None
        delete, line_id, item_id = matches.pop()
        if delete:
            if removed is not None:
                return None
            removed = (line_id, item_id)
        else:
            kept.add(line_id)
    if removed is None or removed[0] in kept:
        return None
    return RemoveLineOp(op="remove_line", target_line_id=removed[0], target_item_id=removed[1])


@dataclass(frozen=True)
class SanitizedPlan:
    ordered_write_ops: list[DomainOp]
    inquiries: list[AskInquiryOp]
    policy_inquiries: list[AskInquiryOp]
    conversational_ops: list[ConversationalOp]
    routing_ops: list[RouteOtherBusinessOp]
    has_write_op: bool
    requires_procurement_admit: bool
    recipients_to_check: list[str]
    conflict_clarify: bool
    conflict_reason: str | None
    requested_quote: bool
    requested_withdraw: bool
    suppress_irreversible: bool
    suppressed_irreversible_ops: list[WithdrawProcurementOp | RequestQuoteOp]


@dataclass(frozen=True)
class ReduceResult:
    draft: dict[str, Any]
    pending_item_line_id: str | None = None
    ask_type: Literal["item", "quantity", "line", "assignees", "budget", "withdrawn"] | None = None
    invalid_item_id: str | None = None
    hard_condition: bool = False


def _target_index(
    op: UpdateLineOp | RemoveLineOp, lines: Sequence[dict[str, Any]], *, implicit: bool
) -> int | None:
    if op.target_line_id is None and op.target_item_id is None:
        return 0 if implicit and len(lines) == 1 else None
    matches = [
        i
        for i, line in enumerate(lines)
        if (op.target_line_id is None or line.get("line_id") == op.target_line_id)
        and (op.target_item_id is None or line.get("item_id") == op.target_item_id)
    ]
    return matches[0] if len(matches) == 1 else None


def _conflict(ops: Sequence[DomainOp], lines: Sequence[dict[str, Any]]) -> str | None:
    if any(isinstance(op, WithdrawProcurementOp) and op.scope == "purchase" for op in ops):
        if any(isinstance(op, RequestQuoteOp) for op in ops):
            return "withdrawal_with_quote"
        if any(isinstance(op, _WRITE_ORDER[:4]) for op in ops):
            return "withdrawal_with_draft_edit"
    updates = [op for op in ops if isinstance(op, UpdateLineOp)]
    removals = [op for op in ops if isinstance(op, RemoveLineOp)]
    for update in updates:
        update_index = _target_index(update, lines, implicit=True)
        for remove in removals:
            if (
                (
                    update.target_line_id is not None
                    and update.target_line_id == remove.target_line_id
                )
                or (
                    update.target_item_id is not None
                    and update.target_item_id == remove.target_item_id
                )
                or (
                    update_index is not None
                    and update_index == _target_index(remove, lines, implicit=True)
                )
            ):
                return "update_and_remove_same_line"
    return None


def sanitize_and_order_ops(
    proposal: TurnProposal,
    *,
    draft: dict[str, Any] | None = None,
    validation_denied: bool = False,
    missing_slots: bool = False,
    explicit_conflict: tuple[str, ...] | None = None,
) -> SanitizedPlan:
    """Plan a turn. The caller must admit writes and check all recipients before any inquiry.

    Re-plan with the trusted validation and slot results before dispatching a
    withdrawal or quote. A denial removes *all* writes, not just side effects.
    """
    # Phase 0: detect contradictory writes and strip greetings from business turns.
    ops = proposal.ops
    conflict_reason = _conflict(ops, _existing_lines(draft or {}))
    if explicit_conflict and conflict_reason is None:
        conflict_reason = "update_and_remove_same_line"
    has_business = any(not isinstance(op, ConversationalOp) for op in ops)
    conversation = [
        op
        for op in ops
        if isinstance(op, ConversationalOp) and (not has_business or op.op != "chitchat")
    ]

    # Phase 1: collect the entire authorization boundary, even for a suppressed plan.
    has_write = any(isinstance(op, _WRITE_ORDER) for op in ops)
    inquiries = [op for op in ops if isinstance(op, AskInquiryOp)]
    routing = [op for op in ops if isinstance(op, RouteOtherBusinessOp)]
    recipients = list(
        dict.fromkeys(
            token
            for op in ops
            if isinstance(op, (AddLineOp, UpdateLineOp))
            for token in op.recipients or ()
        )
    )

    # Phases 2 and 3: shared metadata, then deletes, edits and additions.
    reversible = [op for cls in _WRITE_ORDER[:4] for op in ops if isinstance(op, cls)]

    # Phase 4: separately expose original requests, including those that cannot run.
    irreversible = [op for op in ops if isinstance(op, _IRREVERSIBLE)]
    suppress = bool(
        inquiries
        or conversation
        or routing
        or conflict_reason
        or validation_denied
        or missing_slots
    )
    return SanitizedPlan(
        ordered_write_ops=(
            []
            if conflict_reason or validation_denied
            else [*reversible, *([] if suppress else irreversible)]
        ),
        inquiries=inquiries,
        policy_inquiries=[op for op in inquiries if op.topic == "policy"],
        conversational_ops=conversation,
        routing_ops=routing,
        has_write_op=has_write,
        requires_procurement_admit=has_write or bool(explicit_conflict),
        recipients_to_check=recipients,
        conflict_clarify=conflict_reason is not None,
        conflict_reason=conflict_reason,
        requested_quote=any(isinstance(op, RequestQuoteOp) for op in irreversible),
        requested_withdraw=any(isinstance(op, WithdrawProcurementOp) for op in irreversible),
        suppress_irreversible=suppress,
        suppressed_irreversible_ops=irreversible if suppress else [],
    )


_EXPLICIT_APPEND = re.compile(
    r"(?:^|[，,。；;])\s*(?:请|帮我|我想|我要|然后|麻烦)?\s*"
    r"(?:再\s*(?:添|加|买|采购)|另(?:外)?\s*(?:增加|加|添|买)|追加|新增|加一项|"
    r"\b(?:also add|add another)\b)",
    re.I,
)


def ground_line_adds(proposal, text, prior, catalog):
    """Verify catalog grounding for model-proposed SKUs and protect pending selections."""
    if not catalog or not isinstance(proposal, TurnProposal):
        return proposal
    # Use the same IDs as the reducer's scoreboard. Legacy state is normalized by
    # the caller in the same way it normalizes before projecting model edits.
    state = reduce_procurement_draft(prior, [], catalog=catalog).draft
    lines = state.get("lines", [])
    pending = [line for line in lines if not line.get("item_id")]
    asks_item = (prior.get("ask") or {}).get("type") == "item" or bool(pending)
    ids = {row["item_id"] for row in catalog}
    matched_ids = {row["item_id"] for row in catalog_matches(text, catalog)}
    explicit_append = bool(_EXPLICIT_APPEND.search(text))
    add_count = sum(isinstance(op, AddLineOp) for op in proposal.ops)
    clarify = TurnProposal(schema_version=2, ops=[ConversationalOp(op="clarify_needed")])
    changed = []
    for op in proposal.ops:
        if isinstance(op, AddLineOp):
            if op.item_id is not None and (op.item_id not in ids or op.item_id not in matched_ids):
                if asks_item:
                    return clarify
                op = op.model_copy(update={"item_id": None})
            if asks_item and not explicit_append and op.item_id:
                if (
                    len(pending) != 1
                    or add_count != 1
                    or matched_ids != {op.item_id}
                    or any(line.get("item_id") == op.item_id for line in lines)
                ):
                    return clarify
                fields = op.model_dump(exclude={"op", "item_id"}, exclude_unset=True)
                changed.append(
                    UpdateLineOp(
                        op="update_line",
                        target_line_id=pending[0]["line_id"],
                        new_item_id=op.item_id,
                        **fields,
                    )
                )
            elif (
                asks_item
                and not explicit_append
                and op.item_id is None
                and len(pending) == 1
                and add_count == 1
            ):
                fields = op.model_dump(exclude={"op", "item_id"}, exclude_unset=True)
                changed.append(
                    UpdateLineOp(
                        op="update_line",
                        target_line_id=pending[0]["line_id"],
                        **fields,
                    )
                )
            else:
                changed.append(op)
        elif (
            isinstance(op, UpdateLineOp)
            and op.new_item_id is not None
            and (op.new_item_id not in ids or op.new_item_id not in matched_ids)
        ):
            return TurnProposal(schema_version=2, ops=[ConversationalOp(op="clarify_needed")])
        else:
            changed.append(op)
    return proposal.model_copy(update={"ops": changed})


def _existing_lines(draft: dict[str, Any]) -> list[dict[str, Any]]:
    if isinstance(lines := draft.get("lines"), list):
        return lines
    saved = draft.get("draft") or {}
    if not saved.get("revision_of") and isinstance(lines := saved.get("lines"), list):
        return deepcopy(lines)
    return []


def _explicit(op: DomainOp, field: str) -> Any:
    return getattr(op, field) if field in op.model_fields_set else None


def _edit_line(
    line: dict[str, Any], op: AddLineOp | UpdateLineOp, assignees: Mapping[str, list[str]]
) -> bool:
    if (quantity := _explicit(op, "quantity")) is not None:
        line.update(
            quantity=quantity if 1 <= quantity <= 10 else None,
            quantity_pending=not 1 <= quantity <= 10,
        )
    for field in _REUSE_FIELDS:
        if (value := _explicit(op, field)) is not None:
            line[field] = value
    recipients = _explicit(op, "recipients")
    if recipients is not None:
        if any(not assignees.get(token) for token in recipients):
            return False
        append = isinstance(op, UpdateLineOp) and op.recipients_mode == "append"
        current = line.get("assignee_ids", []) if append else []
        line["assignee_ids"] = list(
            dict.fromkeys(
                [*current, *(person for token in recipients for person in assignees[token])]
            )
        )
        if line.get("quantity") == len(line["assignee_ids"]):
            line.pop("restore_assignees_pending", None)
    return True


def _hard_condition(line: dict[str, Any]) -> bool:
    return (
        line.get("reuse_mode", line.get("reuse")) == "required"
        or line.get("shortfall_policy") == "block"
    )


def reduce_procurement_draft(
    draft: dict[str, Any] | None,
    ops: Sequence[DomainOp],
    *,
    catalog: Sequence[dict[str, Any]] | Mapping[str, Any],
    resolved_assignees_map: Mapping[str, list[str]] | None = None,
) -> ReduceResult:
    """Apply ordered, admitted draft edits without mutating input or dispatching effects.

    Mapping catalogs are keyed by SKU. The assignee map is keyed by original
    recipient token and contains only IDs already validated by the caller.
    """
    state = deepcopy(draft) if draft is not None else {}
    lines = _existing_lines(state)
    if state.get("intent") == "withdrawn":
        return ReduceResult(
            state, ask_type="withdrawn", hard_condition=any(map(_hard_condition, lines))
        )

    catalog_ids = (
        set(catalog) if isinstance(catalog, Mapping) else {row["item_id"] for row in catalog}
    )
    assignees = resolved_assignees_map or {}
    next_seq = assign_line_ids(lines, state.get("next_line_seq", 1))
    # All target selectors refer to the scoreboard at turn start, not to a
    # line's position or SKU after another operation in the same turn.
    targets = [dict(line) for line in lines]
    by_id = {line["line_id"]: line for line in lines}
    implicit = not any(isinstance(op, AddLineOp) for op in ops)
    unknown_target = unresolved_assignees = invalid_budget = False
    invalid_item_id = None
    for op in ops:
        if isinstance(op, SetDraftMetaOp):
            if (purpose := _explicit(op, "purpose")) is not None and not is_self_use_only_purpose(
                purpose
            ):
                state["purpose"] = purpose
            if (deferred := _explicit(op, "deferred_assignment")) is not None:
                state["deferred_assignment"] = deferred
            if (budget := _explicit(op, "budget_cents")) is not None:
                if budget >= 0:
                    state.update(budget_cents=budget, budget_pending=False)
                else:
                    invalid_budget = True
        elif isinstance(op, AddLineOp):
            item_id = op.item_id
            if item_id is not None and item_id not in catalog_ids:
                if invalid_item_id is None:
                    invalid_item_id = item_id
                item_id = None
            line = {
                "line_id": f"L{next_seq}",
                "item_id": item_id,
                "quantity": None,
                "assignee_ids": [],
                "reuse_mode": "none",
                "shortfall_policy": "unspecified",
                "topup_limit": None,
            }
            next_seq += 1
            unresolved_assignees |= not _edit_line(line, op, assignees)
            lines.append(line)
        elif isinstance(op, (UpdateLineOp, RemoveLineOp)):
            index = _target_index(op, targets, implicit=implicit or isinstance(op, RemoveLineOp))
            line = by_id.get(targets[index]["line_id"]) if index is not None else None
            if line is None:
                unknown_target = True
            elif isinstance(op, RemoveLineOp):
                lines.remove(line)
                del by_id[line["line_id"]]
            else:
                if (item_id := _explicit(op, "new_item_id")) is not None:
                    if item_id in catalog_ids:
                        line["item_id"] = item_id
                    elif invalid_item_id is None:
                        invalid_item_id = item_id
                unresolved_assignees |= not _edit_line(line, op, assignees)

    pending_item = next((line["line_id"] for line in lines if line.get("item_id") is None), None)
    quantity_pending = any(line.get("quantity_pending") for line in lines)
    # Restored investigation predicates constrain the whole draft, not line reuse.
    restored_condition = bool(
        state.get(PREDICATES) or state.get("restored_condition_recheck_required")
    )
    # Older restored lines may omit derived fields; a metadata edit need not add them.
    keep_restored_lines = state.get(RESTORED) and all(isinstance(op, SetDraftMetaOp) for op in ops)
    hard_condition = restored_condition
    for line in lines:
        hard = _hard_condition(line)
        if not keep_restored_lines:
            line["hard_condition"] = hard
        hard_condition |= hard
    if restored_condition:
        state["intent"] = "conditional"
    state.update(
        lines=lines,
        next_line_seq=next_seq,
        quantity_pending=quantity_pending,
        hard_condition=hard_condition,
    )

    ask = None
    if pending_item is not None or invalid_item_id is not None:
        ask = "item"
    elif unknown_target:
        ask = "line"
    elif quantity_pending or any(line.get("quantity") is None for line in lines):
        ask = "quantity"
    elif unresolved_assignees:
        ask = "assignees"
    elif invalid_budget or state.get("budget_pending"):
        ask = "budget"
    return ReduceResult(state, pending_item, ask, invalid_item_id, hard_condition)
