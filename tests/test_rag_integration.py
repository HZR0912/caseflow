"""W3 线上路径：真实 Postgres + pgvector + 全文索引。

离线测试（tests/test_rag.py）覆盖排序与版本逻辑，但它跑不到 SQL：
生成列 `tsv`、`<=>` 余弦算子、`to_tsquery` 的中文表现，都只有连库才能验证。
这组测试用 `HashingEmbedder` 而不调 API——测的是**存储与检索管线**，
不是 embedding 的语义质量，后者由 `eval/run_rag_eval.py --database-url` 单独报告。
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import date
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from core.rag.chunking import load_corpus
from core.rag.embedder import HashingEmbedder
from core.rag.store import PolicyStore

pytestmark = pytest.mark.integration

POLICIES = Path(__file__).resolve().parents[1] / "data" / "policies"
AS_OF = date(2026, 4, 1)
EARLY = date(2025, 6, 1)


def _fresh_table(url: str) -> str:
    """每次建一张独立空表，避免模块级 fixture 的数据把"清空向量"这类测试搞成假阳性。"""
    table = f"policy_chunks_test_{uuid4().hex[:8]}"
    with psycopg.connect(url) as conn:
        conn.execute(
            f"""
            CREATE TABLE {table} (
                chunk_id TEXT PRIMARY KEY,
                doc_key TEXT NOT NULL,
                version TEXT NOT NULL,
                title TEXT NOT NULL,
                section_path TEXT NOT NULL,
                section_key TEXT NOT NULL,
                text TEXT NOT NULL,
                char_start INT NOT NULL,
                char_end INT NOT NULL,
                effective_date DATE NOT NULL,
                superseded_date DATE,
                source TEXT NOT NULL,
                tokens TEXT NOT NULL DEFAULT '',
                tsv TSVECTOR GENERATED ALWAYS AS (to_tsvector('simple', tokens)) STORED,
                embedding vector(1024)
            )
            """
        )
        conn.execute(f"CREATE INDEX ON {table} USING gin (tsv)")
    return table


def _drop(url: str, table: str) -> None:
    with psycopg.connect(url) as conn:
        conn.execute(f"DROP TABLE IF EXISTS {table}")


@pytest.fixture(scope="module")
def store():
    url = os.getenv("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL required for real PostgreSQL integration")
    table = _fresh_table(url)
    policy_store = PolicyStore(url, HashingEmbedder(), table=table)
    chunks, _ = load_corpus(POLICIES)
    policy_store.ingest(chunks)
    try:
        yield policy_store, chunks
    finally:
        _drop(url, table)


def test_ingest_is_idempotent(store):
    policy_store, chunks = store
    assert policy_store.ingest(chunks) == len(chunks)
    with psycopg.connect(policy_store.url) as conn:
        count = conn.execute(f"SELECT count(*) FROM {policy_store.table}").fetchone()[0]
    assert count == len(chunks)


@pytest.mark.parametrize(
    "query,doc_key,clause,new_text,old_text",
    [
        (
            "采购金额分级",
            "procurement-seat",
            "002",
            "500000 分",
            "3000 元以内",
        ),
        (
            "入职开通",
            "access-control",
            "002",
            "已登记员工可为本人",
            "由直属上级在系统内提交",
        ),
    ],
)
def test_p1_current_policy_and_historical_citations_coexist(
    store, query, doc_key, clause, new_text, old_text
):
    from core.rag.citations import verify_citation

    policy_store, chunks = store
    for as_of, version, text in (
        (date(2026, 10, 26), "2026.1", old_text),
        (date(2026, 10, 27), "2026.2", new_text),
    ):
        ranked = policy_store.search(query, top_k=10, as_of=as_of)
        hit = next(h for h in ranked.hits if h.chunk_id == f"{doc_key}@{version}#{clause}")
        assert text in hit.text
        assert not any(
            h.doc_key == doc_key and h.section_key == hit.section_key and h.version != version
            for h in ranked.hits
        )
    old = next(c for c in chunks if c.chunk_id == f"{doc_key}@2026.1#{clause}")
    # Loading the new version preserves the old source and offsets for frozen approvals.
    saved = policy_store._load([old.chunk_id], {old.chunk_id: 1.0})[0]
    assert saved.text == old.text
    assert verify_citation(saved, old.text).ok


@pytest.mark.parametrize(
    "query,clause,current_text,historical_text",
    [
        ("入职开通", "002", "不需再次点击开工", "按冻结计划显式开工"),
        ("权限分级", "005", "独立安全关口", "多关口尚未开放时"),
    ],
)
def test_p5_current_policy_and_historical_citations_coexist(
    store, query, clause, current_text, historical_text
):
    from core.rag.citations import verify_citation

    policy_store, chunks = store
    old = next(c for c in chunks if c.chunk_id == f"access-control@2026.2#{clause}")
    _, docs = load_corpus(POLICIES)
    documents = {doc.doc_id: doc for doc in docs}
    for as_of, version, text in (
        (date(2026, 10, 28), "2026.2", historical_text),
        (date(2026, 10, 30), "2026.3", current_text),
    ):
        ranked = policy_store.search(query, top_k=10, as_of=as_of)
        hit = next(h for h in ranked.hits if h.chunk_id == f"access-control@{version}#{clause}")
        assert text in hit.text
        assert hit.source == f"access-control@{version}.md"
        assert (
            documents[f"access-control@{version}"].body[hit.char_start : hit.char_end] == hit.text
        )
        assert verify_citation(hit, hit.text).ok
        assert not any(
            h.doc_key == "access-control"
            and h.section_key == hit.section_key
            and h.version != version
            for h in ranked.hits
        )
        if version == "2026.2":
            assert not any(
                h.doc_key == "access-control" and h.version == "2026.3"
                for h in [*ranked.hits, *ranked.superseded]
            )
        else:
            assert old.chunk_id in {h.chunk_id for h in ranked.superseded}
    saved = policy_store._load([old.chunk_id], {old.chunk_id: 1.0})[0]
    assert saved.text == old.text
    assert documents["access-control@2026.2"].body[saved.char_start : saved.char_end] == old.text
    assert verify_citation(saved, old.text).ok


def test_text_route_works_without_embeddings():
    """**独立建表、只写文本**，确保向量路真的没有候选。

    原先这个测试复用模块级 fixture 的表，`ingest(embed=False)` 又因 COALESCE 没清掉旧向量，
    于是它实际是走向量路通过的——全文路回 0 行它照样绿。现在两者都堵上了。
    """
    url = os.getenv("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL required for real PostgreSQL integration")
    table = _fresh_table(url)
    try:
        policy_store = PolicyStore(url, HashingEmbedder(), table=table)
        chunks, _ = load_corpus(POLICIES)
        policy_store.ingest(chunks, embed=False)

        with psycopg.connect(url) as conn:
            nulls = conn.execute(
                f"SELECT count(*) FROM {table} WHERE embedding IS NULL"
            ).fetchone()[0]
        assert nulls == len(chunks), "ingest(embed=False) 必须真的把向量清空"

        ranked = policy_store.search("生产环境权限最长多少天", top_k=5, as_of=AS_OF)
        assert "vector" not in ranked.routes, "没有向量时不应出现向量路"
        assert ranked.routes.get("text", 0) > 0
        assert "access-control@2026.1#006" in [hit.chunk_id for hit in ranked.hits]
    finally:
        _drop(url, table)


def test_text_route_returns_hits_for_every_eval_case():
    """回归：plainto_tsquery 的 AND 语义曾让 12 条评测查询全部 0 命中。"""
    url = os.getenv("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL required for real PostgreSQL integration")
    table = _fresh_table(url)
    try:
        policy_store = PolicyStore(url, None, table=table)
        chunks, _ = load_corpus(POLICIES)
        policy_store.ingest(chunks, embed=False)
        payload = json.loads(
            (Path(__file__).resolve().parents[1] / "eval" / "rag_cases.json").read_text(
                encoding="utf-8"
            )
        )
        as_of = date.fromisoformat(payload["as_of"])
        empty = [
            case["id"]
            for case in payload["cases"]
            if not policy_store._text_route(case["query"], 30, as_of)
        ]
        assert empty == [], f"全文路零命中的用例：{empty}"
    finally:
        _drop(url, table)


def test_vector_route_uses_pgvector_cosine(store):
    policy_store, _ = store
    ranked = policy_store.search("实习生账号有效期", top_k=5, as_of=AS_OF)
    assert ranked.routes.get("vector", 0) > 0, "向量路应当返回候选"


def test_version_resolution_holds_in_sql(store):
    policy_store, _ = store
    ranked = policy_store.search("上海出差住宿上限", top_k=5, as_of=AS_OF)
    ids = [hit.chunk_id for hit in ranked.hits]
    assert "travel-expense@2026.1#005" in ids
    assert "travel-expense@2025.2#005" not in ids
    assert "travel-expense@2025.2#005" in [hit.chunk_id for hit in ranked.superseded]


def test_as_of_switches_effective_version(store):
    policy_store, _ = store
    ranked = policy_store.search("上海出差住宿上限", top_k=5, as_of=EARLY)
    assert "travel-expense@2025.2#005" in [hit.chunk_id for hit in ranked.hits]


def test_context_block_is_numbered_consistently(store):
    policy_store, _ = store
    ranked = policy_store.search("报销时限", top_k=3, as_of=AS_OF)
    context = ranked.as_context()
    for index in range(1, len(ranked.hits) + 1):
        assert f"[{index}]" in context


def test_recall_limit_breaks_equal_scores_by_chunk_id():
    """相同文本/向量逆序入库，在 LIMIT 截断前必须有确定的次序。"""
    url = os.getenv("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL required for real PostgreSQL integration")
    table = _fresh_table(url)
    try:
        policy_store = PolicyStore(url, HashingEmbedder(), table=table)
        chunks, _ = load_corpus(POLICIES)
        fixtures = [
            replace(chunks[0], chunk_id=f"tie-{suffix}", text="needle")
            for suffix in ("c", "b", "a")
        ]
        policy_store.ingest(fixtures)
        assert policy_store._text_route("needle", 2, AS_OF) == ["tie-a", "tie-b"]
        assert policy_store._vector_route("needle", 2, AS_OF) == ["tie-a", "tie-b"]
    finally:
        _drop(url, table)


def test_document_term_frequency_affects_postgres_ranking():
    url = os.getenv("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL required for real PostgreSQL integration")
    table = _fresh_table(url)
    try:
        policy_store = PolicyStore(url, None, table=table)
        chunks, _ = load_corpus(POLICIES)
        policy_store.ingest(
            [
                replace(chunks[0], chunk_id="a-once", text="needle"),
                replace(chunks[0], chunk_id="z-repeated", text="needle needle needle"),
            ],
            embed=False,
        )
        assert policy_store._text_route("needle", 2, AS_OF) == ["z-repeated", "a-once"]
    finally:
        _drop(url, table)
