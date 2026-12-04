"""Bounded policy coreference and shared retrieval-evaluation inputs."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from core.rag.tokenizer import normalize

MAX_QUERY_LENGTH = 200
_POLICY_ANCHOR = re.compile(
    r"制度|规定|条款|审批|签字|报销|退款|退订|席位|开通|权限|有效期|采购|差旅|出差|离职"
)
_ANCHOR_TOO_BROAD = re.compile(r"(?:(?:公司)?(?:采购|差旅)?(?:制度|规定|条款)(?:是什么|有哪些)?)")
_CATALOG = re.compile(r"库存|现货|多少钱|价格多少|有货吗|(?:直接|帮我)(?:买|下单)")
_FOLLOWUP = re.compile(
    r"(?:那[么,， ]*)?(?:(?:跨部门|实习生|正式员工|离职|外包|超了|逾期了|到期了|"
    r"预算外|没用过|已开通|已经开通)(?:又)?(?:呢|怎么办|怎么处理)|"
    r"(?:这款|该款|这个|该项|这笔|这条|那笔|那条)(?:[^。！？?!；;]{1,32}))"
)


def needs_coreference_rewrite(query: str) -> bool:
    normalized = normalize(query).rstrip("?？。!！")
    if _CATALOG.search(normalized) and not _POLICY_ANCHOR.search(normalized):
        return False
    return _FOLLOWUP.fullmatch(normalized) is not None


def rewrite_policy_query(query: str, history: str | Sequence[str] | None) -> str | None:
    if not history or not needs_coreference_rewrite(query):
        return None
    previous = history if isinstance(history, str) else history[-1]
    if not isinstance(previous, str):
        return None
    anchor = normalize(previous)
    if (
        not anchor
        or len(anchor) > MAX_QUERY_LENGTH
        or not _POLICY_ANCHOR.search(anchor)
        or _ANCHOR_TOO_BROAD.fullmatch(anchor.rstrip("?？。!！"))
        or needs_coreference_rewrite(anchor)
        or re.search(r"[?？；;。].+", anchor)
    ):
        return None
    rewritten = f"{anchor.rstrip('?？。!！')}；{query.strip()}"
    return rewritten if len(rewritten) <= MAX_QUERY_LENGTH else None


def retrieval_queries(query: str, extra_queries: Sequence[str] | None) -> tuple[str, ...]:
    """Preserve the raw primary; admit only the first distinct, nonblank rewrite."""
    primary_key = normalize(query)
    for extra in extra_queries or ():
        if (extra_key := normalize(extra)) and extra_key != primary_key:
            return query, extra
    return (query,)


@dataclass(frozen=True)
class PreparedQuery:
    query: str
    as_of: date
    doc_keys: list[str] | None
    extra_queries: tuple[str, ...]

    @property
    def queries(self) -> tuple[str, ...]:
        return (self.query, *self.extra_queries)


def prepare_eval_query(case: dict, default_as_of: str) -> PreparedQuery:
    query = case["query"]
    rewritten = rewrite_policy_query(query, case.get("history"))
    return PreparedQuery(
        query=query,
        as_of=date.fromisoformat(case.get("as_of", default_as_of)),
        doc_keys=case.get("doc_keys"),
        extra_queries=(rewritten,) if rewritten else (),
    )
