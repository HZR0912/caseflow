"""Explicit corpus refresh: `python -m core.rag.ingest` (run after migrations)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path

from core.rag.chunking import Chunk, load_corpus
from core.rag.embedder import make_online_embedder
from core.rag.ranking import section_key_of
from core.rag.store import PolicyStore
from core.rag.tokenizer import normalize

POLICIES = Path(__file__).resolve().parents[2] / "data" / "policies"
CONTEXT_PREFIX_SOURCE = "source-template"
# Clause-local terms for the source concepts that users often express colloquially.
_CLAUSE_ALIASES = {
    ("procurement-seat", "采购金额分级"): (
        "买软件 软件采购金额 高额采购 财务签字 采购审批 超过阈值需要审批"
    ),
    ("procurement-seat", "退款条件"): "买错了工具 已经开通 还能退多少钱 退款期限",
    ("travel-expense", "国内住宿标准"): "出差住宿一晚 住宿上限 酒店一晚最多能报多少",
    ("travel-expense", "报销时限"): "出差回来 差旅报销期限 多久之内要报销",
    ("travel-expense", "说明与修订"): "办法发布部门 制度解释部门",
    ("travel-expense", "解释与修订"): "办法发布部门 制度解释部门 哪个部门发布",
    ("travel-expense", "伙食补贴"): "差旅伙食补贴 出差吃饭补贴 一天多少钱",
    ("travel-expense", "出差期间加班"): "差旅伙食补贴不与加班重复计算",
    ("travel-expense", "紧急出差"): "紧急出差 来不及提前申请 事后补审批 返程补交申请",
    ("access-control", "批量授权"): "批量开权限 多人开权限需要谁批",
    ("access-control", "实习生与外包"): "实习生账号有效期 实习生权限制度 权限允许范围",
}


def build_context_prefix(chunk: Chunk) -> str:
    """Build a retrieval hint using headings and existing clause facts, not model text."""
    section = section_key_of(chunk.section_path)
    excerpt = normalize(chunk.text)
    labels = _CLAUSE_ALIASES.get((chunk.doc_key, section), section)
    return f"{chunk.title} | {labels} | {excerpt}"[:100].rstrip()


def with_context_prefixes(
    chunks: list[Chunk],
    context_prefixes: Mapping[str, str] | None = None,
    *,
    generator: Callable[[Chunk], str] = build_context_prefix,
) -> list[Chunk]:
    supplied = context_prefixes or {}
    return [
        replace(
            c,
            context_prefix=(
                supplied[c.chunk_id] if c.chunk_id in supplied else c.context_prefix or generator(c)
            ),
        )
        for c in chunks
    ]


async def _refresh(args: argparse.Namespace, chunks: list[Chunk]) -> tuple[int, str]:
    embedder = None if args.text_only else make_online_embedder()
    try:
        async with PolicyStore(args.database_url, embedder) as store:
            # DashScope text-embedding-v3 accepts at most 10 texts in one request.
            count = await store.ingest(chunks, batch=10, embed=embedder is not None)
        return count, embedder.name if embedder else "disabled"
    finally:
        if embedder is not None:
            embedder.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", default=os.getenv("DATABASE_URL"))
    parser.add_argument("--policies", type=Path, default=POLICIES)
    parser.add_argument("--context-prefixes", type=Path, help="JSON mapping of chunk ID to prefix")
    parser.add_argument("--text-only", action="store_true", help="Index text and clear vectors")
    args = parser.parse_args()
    if not args.database_url:
        parser.error("set DATABASE_URL or pass --database-url")
    chunks, _ = load_corpus(args.policies)
    if not chunks:
        parser.error("no policy chunks found")
    prefixes = (
        json.loads(args.context_prefixes.read_text(encoding="utf-8"))
        if args.context_prefixes
        else {}
    )
    if not isinstance(prefixes, dict) or not all(isinstance(v, str) for v in prefixes.values()):
        parser.error("--context-prefixes must be a JSON mapping of chunk IDs to strings")
    unknown_ids = prefixes.keys() - {chunk.chunk_id for chunk in chunks}
    if unknown_ids:
        parser.error(f"unknown chunk IDs in --context-prefixes: {sorted(unknown_ids)}")
    chunks = with_context_prefixes(chunks, prefixes)
    count, vector_mode = asyncio.run(
        _refresh(args, chunks),
        loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else None,
    )
    print(
        json.dumps(
            {
                "indexed_chunks": count,
                "context_prefix_source": "mapping+source-template"
                if prefixes
                else CONTEXT_PREFIX_SOURCE,
                "mapped_prefixes": len(prefixes),
                "embedder": vector_mode,
            }
        )
    )


if __name__ == "__main__":
    main()
