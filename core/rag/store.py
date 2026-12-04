"""Async PostgreSQL policy retrieval and transactional corpus indexing."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import date

import psycopg
from pgvector.psycopg import register_vector_async
from psycopg import sql
from psycopg_pool import AsyncConnectionPool, PoolClosed, PoolTimeout, TooManyRequests

from core.rag.chunking import Chunk, index_text
from core.rag.embedder import DIM, DashScopeEmbedder, Embedder
from core.rag.query_context import retrieval_queries
from core.rag.ranking import (
    Candidate,
    QueryCoverage,
    Ranked,
    finish_ranking,
    rrf_fuse,
    section_key_of,
)
from core.rag.tokenizer import normalize, to_or_tsquery, to_tsquery_text, tokenize

logger = logging.getLogger(__name__)
_POOL_FAILURES = (PoolClosed, PoolTimeout, TooManyRequests, psycopg.OperationalError)


class PolicyStoreUnavailable(RuntimeError):
    code = "policy_store_unavailable"

    def __init__(self) -> None:
        super().__init__(self.code)


class PolicyStoreNotReady(PolicyStoreUnavailable):
    code = "policy_index_not_ready"


async def _configure(conn: psycopg.AsyncConnection) -> None:
    try:
        await register_vector_async(conn)
    except Exception as exc:
        logger.error("policy_vector_registration_failed", extra={"error_type": type(exc).__name__})
        raise RuntimeError("policy_vector_registration_failed") from None


class PolicyStore:
    def __init__(
        self, database_url: str, embedder: Embedder | None = None, table: str = "policy_chunks"
    ):
        self.url = database_url
        self.embedder = embedder
        self.table = table
        self._pool = AsyncConnectionPool(
            database_url.replace("postgresql+psycopg://", "postgresql://"),
            min_size=0,
            max_size=8,
            max_waiting=32,
            timeout=5,
            open=False,
            kwargs={
                "autocommit": True,
                "connect_timeout": 5,
                "application_name": "caseflow-policy",
            },
            configure=_configure,
            check=AsyncConnectionPool.check_connection,
            name="policy",
        )
        self._embedding_slots = asyncio.Semaphore(4)

    async def open(self) -> None:
        try:
            await self._pool.open()
        except Exception as exc:
            raise PolicyStoreUnavailable() from exc

    async def close(self) -> None:
        await self._pool.close()

    async def __aenter__(self) -> PolicyStore:
        await self.open()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    async def _embed(self, texts: list[str]) -> list[list[float]]:
        embedder = self.embedder
        if embedder is None:
            raise ValueError("missing_policy_embedder")
        await self._embedding_slots.acquire()
        work = asyncio.create_task(asyncio.to_thread(embedder.embed, texts))

        def release(task: asyncio.Task) -> None:
            self._embedding_slots.release()
            if not task.cancelled():
                task.exception()  # Also observe errors after the awaiting request is cancelled.

        work.add_done_callback(release)
        vectors = await asyncio.shield(work)
        if len(vectors) != len(texts) or any(
            len(vector) != DIM or not all(math.isfinite(value) for value in vector)
            for vector in vectors
        ):
            raise ValueError("invalid_policy_embeddings")
        return vectors

    def _sql(self, statement: str) -> sql.Composed:
        return sql.SQL(statement).format(table=sql.Identifier(self.table))

    async def ingest(
        self,
        chunks: list[Chunk],
        *,
        batch: int = 32,
        embed: bool = True,
        context_prefixes: Mapping[str, str] | None = None,
    ) -> int:
        """Upsert one corpus in a transaction; embed=False overwrites vectors with NULL."""
        if batch < 1:
            raise ValueError("batch must be positive")
        if context_prefixes is not None:
            chunks = [
                replace(c, context_prefix=context_prefixes.get(c.chunk_id, c.context_prefix))
                for c in chunks
            ]
        texts = [index_text(c) for c in chunks]
        vectors: list[list[float] | None] = [None] * len(chunks)
        if embed and self.embedder is not None:
            if isinstance(self.embedder, DashScopeEmbedder):
                batch = min(batch, self.embedder.max_batch_size)
            for start in range(0, len(chunks), batch):
                vectors[start : start + batch] = await self._embed(texts[start : start + batch])

        try:
            async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
                await cur.executemany(
                    self._sql("""
                        INSERT INTO {table}
                            (chunk_id, doc_key, version, title, section_path, section_key, text,
                             char_start, char_end, effective_date, superseded_date, source,
                             context_prefix, tokens, embedding)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT (chunk_id) DO UPDATE SET
                            doc_key = EXCLUDED.doc_key, version = EXCLUDED.version,
                            title = EXCLUDED.title, section_path = EXCLUDED.section_path,
                            section_key = EXCLUDED.section_key, text = EXCLUDED.text,
                            char_start = EXCLUDED.char_start, char_end = EXCLUDED.char_end,
                            effective_date = EXCLUDED.effective_date,
                            superseded_date = EXCLUDED.superseded_date, source = EXCLUDED.source,
                            context_prefix = EXCLUDED.context_prefix, tokens = EXCLUDED.tokens,
                            embedding = EXCLUDED.embedding
                        """),
                    [
                        (
                            c.chunk_id,
                            c.doc_key,
                            c.version,
                            c.title,
                            c.section_path,
                            section_key_of(c.section_path),
                            c.text,
                            c.char_start,
                            c.char_end,
                            c.effective_date,
                            c.superseded_date,
                            c.source,
                            c.context_prefix,
                            to_tsquery_text(tokenize(text)),
                            vector,
                        )
                        for c, text, vector in zip(chunks, texts, vectors, strict=True)
                    ],
                )
        except (psycopg.Error, *_POOL_FAILURES) as exc:
            raise PolicyStoreUnavailable() from exc
        return len(chunks)

    async def _vector_route(
        self, query: str, recall: int, as_of: date, doc_keys: Sequence[str] | None = None
    ) -> list[str]:
        if self.embedder is None or not normalize(query):
            return []
        vector = (await self._embed([normalize(query)]))[0]
        scope = list(doc_keys) if doc_keys is not None else None
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                self._sql("""
                    SELECT chunk_id FROM {table}
                    WHERE embedding IS NOT NULL AND effective_date <= %s
                      AND (%s::text[] IS NULL OR doc_key = ANY(%s::text[]))
                    ORDER BY embedding <=> %s::vector, chunk_id ASC
                    LIMIT %s
                    """),
                (as_of, scope, scope, vector, recall),
            )
            return [row[0] for row in await cur.fetchall()]

    async def _text_route(
        self, query: str, recall: int, as_of: date, doc_keys: Sequence[str] | None = None
    ) -> list[str]:
        query_text = to_or_tsquery(tokenize(query))
        if not query_text:
            return []
        scope = list(doc_keys) if doc_keys is not None else None
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                self._sql("""
                    SELECT chunk_id FROM {table}
                    WHERE tsv @@ to_tsquery('simple', %s) AND effective_date <= %s
                      AND (%s::text[] IS NULL OR doc_key = ANY(%s::text[]))
                    ORDER BY ts_rank(tsv, to_tsquery('simple', %s)) DESC, chunk_id ASC
                    LIMIT %s
                    """),
                (query_text, as_of, scope, scope, query_text, recall),
            )
            return [row[0] for row in await cur.fetchall()]

    async def search(
        self,
        query: str,
        *,
        top_k: int = 5,
        recall: int = 30,
        as_of: date | None = None,
        include_superseded: bool = True,
        doc_keys: Sequence[str] | None = None,
        extra_queries: Sequence[str] | None = None,
    ) -> Ranked:
        if doc_keys is not None and not doc_keys:
            return Ranked()
        as_of = as_of or date.today()
        queries = retrieval_queries(query, extra_queries)
        work = {}
        for index, item in enumerate(queries):
            suffix = f"_rewrite_{index}" if index else ""
            work[f"text{suffix}"] = self._text_route(item, recall, as_of, doc_keys)
            if self.embedder is not None:
                work[f"vector{suffix}"] = self._vector_route(item, recall, as_of, doc_keys)
        results = await asyncio.gather(*work.values(), return_exceptions=True)
        routes: dict[str, list[str]] = {}
        degraded: dict[str, str] = {}
        failure = None
        pool_failure = None
        for name, result in zip(work, results, strict=True):
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, Exception):
                failure = result
                if isinstance(result, _POOL_FAILURES):
                    pool_failure = result
                reason = type(result).__name__
                degraded[name] = reason
                logger.warning(
                    "policy_route_degraded",
                    extra={"route": name, "reason": "route_failed", "error_type": reason},
                )
            elif isinstance(result, BaseException):
                raise result
            else:
                routes[name] = result
        if pool_failure is not None or not routes:
            raise PolicyStoreUnavailable() from (pool_failure or failure)

        fused = rrf_fuse(list(routes.values()))
        try:
            if not fused:
                async with self._pool.connection() as conn:
                    cur = await conn.execute(self._sql("SELECT EXISTS (SELECT 1 FROM {table})"))
                    if not (await cur.fetchone())[0]:
                        raise PolicyStoreNotReady()
                return Ranked(degraded_routes=degraded)
            order = sorted(fused, key=lambda cid: (-fused[cid], cid))
            candidates = await self._load(order, fused)
            terms = await self._corpus_terms(as_of, doc_keys)
        except (psycopg.Error, *_POOL_FAILURES) as exc:
            raise PolicyStoreUnavailable() from exc
        return finish_ranking(
            candidates,
            routes=routes,
            degraded_routes=degraded,
            coverage=QueryCoverage(terms, queries),
            as_of=as_of,
            top_k=top_k,
            include_superseded=include_superseded,
        )

    async def _corpus_terms(
        self, as_of: date, doc_keys: Sequence[str] | None
    ) -> dict[str, set[str]]:
        scope = list(doc_keys) if doc_keys is not None else None
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                self._sql("""
                    SELECT chunk_id, tokens FROM {table} WHERE effective_date <= %s
                      AND (%s::text[] IS NULL OR doc_key = ANY(%s::text[]))
                    """),
                (as_of, scope, scope),
            )
            return {chunk_id: set(tokens.split()) for chunk_id, tokens in await cur.fetchall()}

    async def _load(self, chunk_ids: list[str], scores: dict[str, float]) -> list[Candidate]:
        if not chunk_ids:
            return []
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                self._sql("""
                    SELECT chunk_id, doc_key, version, title, section_path, section_key, text,
                           source, char_start, char_end, effective_date, superseded_date
                    FROM {table} WHERE chunk_id = ANY(%s)
                    """),
                (chunk_ids,),
            )
            by_id = {row[0]: row for row in await cur.fetchall()}
        return [Candidate(*by_id[cid], score=scores[cid]) for cid in chunk_ids if cid in by_id]
