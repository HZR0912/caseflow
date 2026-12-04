"""Offline BM25 and optional explicit vectors, with the shared retrieval policy."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

from core.rag.bm25 import BM25
from core.rag.chunking import Chunk, index_text
from core.rag.embedder import Embedder, cosine
from core.rag.query_context import retrieval_queries
from core.rag.ranking import (
    Candidate,
    QueryCoverage,
    Ranked,
    finish_ranking,
    rrf_fuse,
    section_key_of,
)
from core.rag.tokenizer import normalize


class OfflineIndex:
    def __init__(self, chunks: list[Chunk], embedder: Embedder | None = None):
        self.chunks = {chunk.chunk_id: chunk for chunk in chunks}
        documents = [(chunk.chunk_id, index_text(chunk)) for chunk in self.chunks.values()]
        self.bm25 = BM25(documents)
        self.terms = {
            cid: set(terms) for cid, terms in zip(self.bm25.ids, self.bm25.tokens, strict=True)
        }
        self.embedder = embedder
        self.vectors = (
            dict(zip(self.chunks, embedder.embed([text for _, text in documents]), strict=True))
            if embedder is not None and documents
            else {}
        )

    def _vector_route(self, query: str, recall: int, eligible: set[str]) -> list[str]:
        if self.embedder is None or not eligible or not normalize(query):
            return []
        query_vector = self.embedder.embed([normalize(query)])[0]
        scored = [(cid, cosine(query_vector, self.vectors[cid])) for cid in eligible]
        scored.sort(key=lambda pair: (-pair[1], pair[0]))
        return [cid for cid, _score in scored[:recall]]

    def _text_route(self, query: str, recall: int, eligible: set[str]) -> list[str]:
        hits = self.bm25.search(query, len(self.chunks))
        return [cid for cid, _score in hits if cid in eligible][:recall]

    def _candidate(self, chunk_id: str, score: float) -> Candidate:
        chunk = self.chunks[chunk_id]
        return Candidate(
            chunk_id=chunk_id,
            doc_key=chunk.doc_key,
            version=chunk.version,
            title=chunk.title,
            section_path=chunk.section_path,
            section_key=section_key_of(chunk.section_path),
            text=chunk.text,
            source=chunk.source,
            char_start=chunk.char_start,
            char_end=chunk.char_end,
            effective_date=chunk.effective_date,
            superseded_date=chunk.superseded_date,
            score=score,
        )

    def search(
        self,
        query: str,
        *,
        top_k: int = 5,
        recall: int = 30,
        as_of: date | None = None,
        include_superseded: bool = True,
        with_vector: bool = False,
        doc_keys: Sequence[str] | None = None,
        extra_queries: Sequence[str] | None = None,
    ) -> Ranked:
        """Default to BM25; explicit hash vectors measure pipeline, not semantic quality."""
        as_of = as_of or date.today()
        scope = set(doc_keys) if doc_keys is not None else None
        eligible = {
            cid
            for cid, chunk in self.chunks.items()
            if chunk.effective_date <= as_of and (scope is None or chunk.doc_key in scope)
        }
        queries = retrieval_queries(query, extra_queries)
        routes: dict[str, list[str]] = {}
        for index, item in enumerate(queries):
            suffix = f"_rewrite_{index}" if index else ""
            routes[f"text{suffix}"] = self._text_route(item, recall, eligible)
            if with_vector and self.embedder is not None:
                routes[f"vector{suffix}"] = self._vector_route(item, recall, eligible)
        fused = rrf_fuse(list(routes.values()))
        order = sorted(fused, key=lambda cid: (-fused[cid], cid))
        return finish_ranking(
            [self._candidate(cid, fused[cid]) for cid in order],
            routes=routes,
            coverage=QueryCoverage({cid: self.terms[cid] for cid in eligible}, queries),
            as_of=as_of,
            top_k=top_k,
            include_superseded=include_superseded,
        )
