"""只读的制度原文回看。

`/v1/plans/preview` 返回的 evidence 已经带了 `chunk_id` 与字符区间，但前端过去
只能展示 `quote` 本身。这个模块按 chunk_id 取回**整篇**制度正文与命中区间，
让"每条结论可点开原文"从设计口号变成可操作的功能。

两个约束：

1. **授权走 OPA**，和项目其它读写入口一样问策略层，不在 API 里另写角色判断。
2. **区间必须回原文可校验。**`doc.body[char_start:char_end]` 与入库时的 `quote`
   逐字比对，对不上返回冲突，而不是把一段"看起来对"的文本交给前端高亮。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from core.assistant.queries import check_text
from core.policy.opa_client import PolicyClient, PolicyQuery, PolicyResource
from core.rag.chunking import load_corpus
from core.rag.ingest import with_context_prefixes
from core.rag.offline import OfflineIndex
from core.rag.store import PolicyStoreNotReady, PolicyStoreUnavailable
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from apps.api.auth import SubjectDep

POLICIES = Path(__file__).resolve().parents[2] / "data" / "policies"

# doc_id#三位序号，doc_id 形如 travel-expense@2026.1
CHUNK_ID = re.compile(r"^[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+#[0-9]{3}$")


@lru_cache(maxsize=1)
def corpus():
    """语料是只读的，进程级缓存一次；测试要换目录时显式 `corpus.cache_clear()`。"""
    chunks, docs = load_corpus(POLICIES)
    return {chunk.chunk_id: chunk for chunk in chunks}, {doc.doc_id: doc for doc in docs}


async def policy_read_decision(request: Request, subject: SubjectDep):
    policy: PolicyClient = request.app.state.policy
    return await policy.authorize(
        PolicyQuery(
            subject=subject,
            action="policy.read",
            resource=PolicyResource(type="policy"),
        )
    )


async def require_policy_read(request: Request, subject: SubjectDep) -> None:
    decision = await policy_read_decision(request, subject)
    if not decision.allow:
        raise HTTPException(
            status_code=403,
            detail={"reason": decision.reason, "policy": "caseflow.authz"},
        )


router = APIRouter(
    prefix="/v1/policies",
    tags=["policies"],
    dependencies=[Depends(require_policy_read)],
)


class ChunkRequest(BaseModel):
    """POST 而不是 GET：引文最长 4000 字，放 query 会撞 URL 长度上限。"""

    model_config = ConfigDict(extra="forbid")

    chunk_id: str = Field(min_length=3, max_length=200)
    quote: str = Field(default="", max_length=4000)


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=200)


async def verified_excerpts(
    query: str,
    subject: SubjectDep,
    *,
    request: Request | None = None,
    select=None,
    doc_keys: Sequence[str] | None = None,
    extra_queries: Sequence[str] | None = None,
    offline: bool = False,
) -> list[dict]:
    options = dict(
        top_k=3,
        include_superseded=False,
        as_of=datetime.now(ZoneInfo("Asia/Shanghai")).date(),
        doc_keys=doc_keys,
        extra_queries=extra_queries,
    )
    if request is not None and not offline:
        try:
            store = getattr(request.app.state, "policy_store", None)
            if store is None:
                raise PolicyStoreNotReady()
            ranked = await store.search(query, **options)
        except PolicyStoreUnavailable as exc:
            raise HTTPException(status_code=503, detail=exc.code) from exc
    else:
        chunks, _ = corpus()
        candidates = [item for item in chunks.values() if select is None or select(item)]
        ranked = OfflineIndex(with_context_prefixes(candidates)).search(query, **options)

    fields = ("chunk_id", "version", "citation", "quote", "char_start", "char_end")
    excerpts = []
    for hit in ranked.hits:
        checked = await chunk(ChunkRequest(chunk_id=hit.chunk_id, quote=hit.text), subject)
        # The canonical chunk's valid span alone cannot detect offsets corrupted in the index.
        if (hit.doc_key, hit.version, hit.char_start, hit.char_end) != (
            checked["doc_key"],
            checked["version"],
            checked["char_start"],
            checked["char_end"],
        ) or not 0 <= hit.char_start < hit.char_end <= len(checked["body"]):
            raise HTTPException(status_code=409, detail="policy_chunk_offset_mismatch")
        if checked["body"][hit.char_start : hit.char_end] != hit.text:
            raise HTTPException(status_code=409, detail="policy_quote_mismatch")
        excerpts.append({key: checked[key] for key in fields})
    return excerpts


@router.post("/search")
async def search(body: SearchRequest, request: Request, subject: SubjectDep) -> dict:
    check_text(body.query)
    return {"items": await verified_excerpts(body.query, subject, request=request)}


@router.post("/chunk")
async def chunk(body: ChunkRequest, subject: SubjectDep) -> dict:
    """按 chunk_id 返回原文。`quote` 可选：给出时校验区间与检索时一致。"""
    chunk_id, quote = body.chunk_id, body.quote
    if not CHUNK_ID.fullmatch(chunk_id):
        raise HTTPException(status_code=422, detail="invalid_chunk_id")
    chunks, docs = corpus()
    found = chunks.get(chunk_id)
    if found is None:
        raise HTTPException(status_code=404, detail="policy_chunk_not_found")
    doc = docs[found.doc_key + "@" + found.version]
    body = doc.body
    if body[found.char_start : found.char_end] != found.text:
        # 语料与入库偏移不一致：宁可报错，也不给前端一段错误的高亮。
        raise HTTPException(status_code=409, detail="policy_chunk_offset_mismatch")
    if quote and quote != found.text:
        raise HTTPException(status_code=409, detail="policy_quote_mismatch")
    return {
        "chunk_id": found.chunk_id,
        "citation": f"{found.title} · {found.section_path}（{found.version}）",
        "doc_key": found.doc_key,
        "version": found.version,
        "title": found.title,
        "source": found.source,
        "section_path": found.section_path,
        "effective_date": found.effective_date.isoformat(),
        "superseded_date": found.superseded_date.isoformat() if found.superseded_date else None,
        "quote": found.text,
        "body": body,
        "char_start": found.char_start,
        "char_end": found.char_end,
        "subject": {"id": subject.id, "role": subject.role},
    }
