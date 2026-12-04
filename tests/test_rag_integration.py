"""Policy retrieval on PostgreSQL with pgvector and the real planning graph."""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio
from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from core.graph.onboarding import PlanningRequest
from core.graph.workflow import HttpPreviewClient, PolicyEvidence, build_planning_graph
from core.policy.opa_client import PolicyClient, PolicySubject
from core.rag.chunking import load_corpus
from core.rag.citations import verify_citation
from core.rag.embedder import DashScopeEmbedder, HashingEmbedder, make_online_embedder
from core.rag.ingest import with_context_prefixes
from core.rag.query_context import prepare_eval_query
from core.rag.store import PolicyStore, PolicyStoreNotReady, PolicyStoreUnavailable
from psycopg import sql
from sqlalchemy import create_engine, text

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[1]
POLICIES = ROOT / "data" / "policies"
AS_OF = date(2026, 4, 1)
EARLY = date(2025, 6, 1)


@pytest.fixture
def database_url():
    if not (url := os.getenv("DATABASE_URL")):
        pytest.skip("DATABASE_URL required for real PostgreSQL integration")
    return url.replace("postgresql+psycopg://", "postgresql://")


@pytest.fixture
def table(database_url):
    name = f"policy_chunks_test_{uuid4().hex[:8]}"
    table_ref = sql.Identifier(name)
    with psycopg.connect(database_url) as conn:
        conn.execute(
            sql.SQL("CREATE TABLE {} (LIKE policy_chunks INCLUDING ALL)").format(table_ref)
        )
    try:
        yield name
    finally:
        with psycopg.connect(database_url) as conn:
            conn.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(table_ref))


@pytest.fixture(scope="module")
def corpus():
    chunks, docs = load_corpus(POLICIES)
    return with_context_prefixes(chunks), {doc.doc_id: doc for doc in docs}


@pytest_asyncio.fixture
async def store(database_url, table, corpus):
    async with PolicyStore(database_url, HashingEmbedder(), table=table) as policy_store:
        await policy_store.ingest(corpus[0])
        yield policy_store


async def test_ingest_prefix_and_body_are_idempotent(store, corpus):
    chunks, docs = corpus
    selected = next(c for c in chunks if c.chunk_id == "procurement-seat@2026.3#002")
    supplied = {selected.chunk_id: "prefixlookup"}
    for _ in range(2):
        assert await store.ingest(chunks, context_prefixes=supplied) == len(chunks)
    with psycopg.connect(store.url) as conn:
        table_ref = sql.Identifier(store.table)
        count = conn.execute(sql.SQL("SELECT count(*) FROM {}").format(table_ref)).fetchone()[0]
        prefix, tokens, source_text, start, end = conn.execute(
            sql.SQL(
                "SELECT context_prefix,tokens,text,char_start,char_end FROM {} WHERE chunk_id=%s"
            ).format(table_ref),
            (selected.chunk_id,),
        ).fetchone()
    assert count == len(chunks)
    assert prefix == "prefixlookup" and tokens.split().count(prefix) == 1
    assert (
        source_text
        == selected.text
        == docs[f"{selected.doc_key}@{selected.version}"].body[start:end]
    )
    ranked = await store.search(prefix, as_of=date(2026, 11, 2))
    assert ranked.hits[0].chunk_id == selected.chunk_id
    assert ranked.hits[0].text == selected.text


@pytest.mark.parametrize(
    "query,doc_key,clause,day,new_version,new_text,old_version,old_text",
    [
        (
            "采购金额分级",
            "procurement-seat",
            "002",
            date(2026, 10, 27),
            "2026.2",
            "500000 分",
            "2026.1",
            "3000 元以内",
        ),
        (
            "入职开通",
            "access-control",
            "002",
            date(2026, 10, 27),
            "2026.2",
            "已登记员工可为本人",
            "2026.1",
            "由直属上级在系统内提交",
        ),
        (
            "入职开通",
            "access-control",
            "002",
            date(2026, 10, 30),
            "2026.3",
            "不需再次点击开工",
            "2026.2",
            "按冻结计划显式开工",
        ),
        (
            "权限分级",
            "access-control",
            "005",
            date(2026, 10, 30),
            "2026.3",
            "独立安全关口",
            "2026.2",
            "多关口尚未开放时",
        ),
        (
            "采购金额分级",
            "procurement-seat",
            "002",
            date(2026, 11, 1),
            "2026.3",
            "先由主管确认业务必要性",
            "2026.2",
            "500000 分",
        ),
    ],
)
async def test_new_versions_and_historical_citations(
    store, corpus, query, doc_key, clause, day, new_version, new_text, old_version, old_text
):
    chunks, docs = corpus
    for as_of, version, quote in (
        (day - timedelta(days=1), old_version, old_text),
        (day, new_version, new_text),
    ):
        ranked = await store.search(query, top_k=10, as_of=as_of, doc_keys=[doc_key])
        hit = next(h for h in ranked.hits if h.chunk_id == f"{doc_key}@{version}#{clause}")
        assert quote in hit.text and hit.source == f"{doc_key}@{version}.md"
        assert docs[f"{doc_key}@{version}"].body[hit.char_start : hit.char_end] == hit.text
        assert verify_citation(hit, hit.text).ok
        assert not any(
            h.section_key == hit.section_key and h.version != version for h in ranked.hits
        )
        if version == old_version:
            assert not any(h.version == new_version for h in ranked.hits + ranked.superseded)
        else:
            assert f"{doc_key}@{old_version}#{clause}" in {h.chunk_id for h in ranked.superseded}
    old = next(c for c in chunks if c.chunk_id == f"{doc_key}@{old_version}#{clause}")
    saved = (await store._load([old.chunk_id], {old.chunk_id: 1.0}))[0]
    assert saved.text == old.text and verify_citation(saved, old.text).ok


async def test_text_only_ingestion_overwrites_embeddings(store, corpus):
    chunks, _ = corpus
    query = "生产环境权限最长多少天"
    assert (await store.search(query, as_of=AS_OF)).routes.get("vector", 0) > 0
    await store.ingest(chunks, embed=False)
    with psycopg.connect(store.url) as conn:
        nulls = conn.execute(
            sql.SQL("SELECT count(*) FROM {} WHERE embedding IS NULL").format(
                sql.Identifier(store.table)
            )
        ).fetchone()[0]
    assert nulls == len(chunks)
    ranked = await store.search(query, as_of=AS_OF)
    assert set(ranked.routes) == {"text"} and not ranked.degraded_routes
    assert "access-control@2026.1#006" in [hit.chunk_id for hit in ranked.hits]


async def test_text_routes_and_ranked_recall_on_shared_evaluation_inputs(
    database_url, table, corpus
):
    payload = json.loads((ROOT / "eval" / "rag_cases.json").read_text(encoding="utf-8"))
    async with PolicyStore(database_url, table=table) as index:
        await index.ingest(corpus[0], embed=False)
        missing = []
        version_failures = []
        for offset, case in enumerate(payload["cases"]):
            prepared = prepare_eval_query(case, payload["as_of"])
            raw, *rewrite = [
                await index._text_route(query, 30, prepared.as_of, prepared.doc_keys)
                for query in prepared.queries
            ]
            if offset < 16:
                assert raw, case["id"]
            assert raw or any(rewrite), case["id"]
            ranked = await index.search(
                prepared.query,
                as_of=prepared.as_of,
                doc_keys=prepared.doc_keys,
                extra_queries=prepared.extra_queries,
            )
            returned = {h.chunk_id for h in ranked.hits}
            if not set(case["expect"]).intersection(returned):
                missing.append(case["id"])
            expected_old = set(case.get("superseded_expect", []))
            if expected_old and (
                not set(case["expect"]).intersection(returned)
                or expected_old & returned
                or not expected_old.issubset(h.chunk_id for h in ranked.superseded)
            ):
                version_failures.append(case["id"])
        assert len(missing) / len(payload["cases"]) <= 0.25, missing
        assert version_failures == []


async def test_sql_version_resolution_and_context_numbering(store):
    query = "上海出差住宿上限"
    ranked = await store.search(query, top_k=5, as_of=AS_OF)
    ids = [hit.chunk_id for hit in ranked.hits]
    assert "travel-expense@2026.1#005" in ids
    assert "travel-expense@2025.2#005" not in ids
    assert "travel-expense@2025.2#005" in [hit.chunk_id for hit in ranked.superseded]
    early = await store.search(query, top_k=5, as_of=EARLY)
    assert "travel-expense@2025.2#005" in [hit.chunk_id for hit in early.hits]
    for index in range(1, len(ranked.hits) + 1):
        assert f"[{index}]" in ranked.as_context()


async def test_document_scope_filters_both_routes_before_limit(store):
    day = date(2026, 11, 2)
    query = "买软件正好五千元，还需要财务签字吗？"
    scoped = ["procurement-seat"]
    ranked = await store.search(query, as_of=day, doc_keys=scoped, top_k=1)
    assert [hit.chunk_id for hit in ranked.hits] == ["procurement-seat@2026.3#002"]
    assert set(ranked.routes) == {"vector", "text"}
    for route in (store._text_route, store._vector_route):
        assert (await route(query, 1, day, scoped))[0].startswith("procurement-seat@")
    assert not (await store.search(query, as_of=day, doc_keys=[])).hits
    assert not (await store.search(query, as_of=day, doc_keys=["no-such-document"])).hits


async def test_ties_are_deterministic_and_text_route_uses_term_frequency(store, corpus):
    base = corpus[0][0]
    fixtures = [replace(base, chunk_id=f"tie-{suffix}", text="needle") for suffix in "cba"]
    await store.ingest(fixtures)
    assert await store._text_route("needle", 2, AS_OF) == ["tie-a", "tie-b"]
    assert await store._vector_route("needle", 2, AS_OF) == ["tie-a", "tie-b"]
    await store.ingest([replace(fixtures[2], text="needle needle needle")], embed=False)
    assert (await store._text_route("needle", 2, AS_OF))[0] == fixtures[2].chunk_id


@pytest.mark.parametrize("with_vector", [False, True])
async def test_rejects_out_of_domain_queries_even_when_routes_find_neighbours(
    database_url, table, corpus, with_vector
):
    async with PolicyStore(
        database_url, HashingEmbedder() if with_vector else None, table
    ) as index:
        await index.ingest(corpus[0], embed=with_vector)
        day = date(2026, 11, 2)
        for query in ("月球轨道舱花卉摆放制度", "火星温室的灌溉审批制度", "z", "z" * 200):
            for scope in (None, ["procurement-seat"]):
                result = await index.search(query, as_of=day, doc_keys=scope)
                assert not result.hits and not result.superseded, (query, scope)
                if with_vector:
                    assert result.routes["vector"] > 0
        assert (await index.search("采购金额分级", as_of=day)).hits


async def test_empty_table_missing_key_and_readiness_recovery(
    database_url, table, corpus, monkeypatch, caplog
):
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    embedder = make_online_embedder()
    assert embedder is None
    assert any(getattr(r, "reason", "") == "missing_api_key" for r in caplog.records)
    async with PolicyStore(database_url, embedder, table) as index:
        with pytest.raises(PolicyStoreNotReady, match="policy_index_not_ready"):
            await index.search("采购审批")
        await index.ingest(corpus[0])
        assert set((await index.search("采购金额分级", as_of=AS_OF)).routes) == {"text"}
        assert not (await index.search("z", doc_keys=["empty-scope"])).hits
    with pytest.raises(PolicyStoreUnavailable):
        await index.search("采购审批")
    assert index._pool.closed


async def test_all_routes_failed_is_not_empty_success(database_url):
    async with PolicyStore(database_url, HashingEmbedder(), f"missing_{uuid4().hex}") as index:
        with pytest.raises(PolicyStoreUnavailable) as exc:
            await index.search("采购审批")
    assert isinstance(exc.value.__cause__, psycopg.errors.UndefinedTable)


async def test_http_embedding_failure_degrades_to_text(database_url, table, corpus, caplog):
    async def unavailable(reader, writer):
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            for line in headers.splitlines():
                if line.lower().startswith(b"content-length:"):
                    await reader.readexactly(int(line.split(b":", 1)[1]))
                    break
            writer.write(
                b"HTTP/1.1 503 Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(unavailable, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        embedder = DashScopeEmbedder("test-key", f"http://127.0.0.1:{port}")
        try:
            async with PolicyStore(database_url, embedder, table) as index:
                await index.ingest(corpus[0], embed=False)
                ranked = await index.search("采购金额分级", as_of=AS_OF)
        finally:
            embedder.close()
    assert ranked.hits and ranked.degraded_routes == {"vector": "HTTPStatusError"}
    assert set(ranked.routes) == {"text"}
    assert any(r.message == "policy_route_degraded" for r in caplog.records)


async def test_pg_query_cancellation_is_propagated_and_connection_recovers(store):
    async with await psycopg.AsyncConnection.connect(store.url) as conn:
        await conn.execute(
            sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(sql.Identifier(store.table))
        )
        pending = asyncio.create_task(store.search("采购金额分级", as_of=AS_OF))
        try:
            async with asyncio.timeout(5):
                while True:
                    cursor = await conn.execute(
                        "SELECT EXISTS (SELECT 1 FROM pg_locks "
                        "WHERE relation=%s::regclass AND NOT granted)",
                        (store.table,),
                    )
                    if (await cursor.fetchone())[0]:
                        break
                    await asyncio.sleep(0.01)
        finally:
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
    assert (await store.search("采购金额分级", as_of=AS_OF)).hits


async def test_real_graph_entry_awaits_policy_store(store, corpus):
    evidence = PolicyEvidence(index=store)
    graph = build_planning_graph(
        PlanningRequest(text="实习生账号最长多久失效", today=AS_OF),
        PolicySubject(id="test-user", role="employee", tenant="acme"),
        PolicyClient("http://127.0.0.1:1"),
        HttpPreviewClient("http://127.0.0.1:1", "Bearer unused"),
        evidence=evidence,
    )
    ranked = await graph.ainvoke({})
    assert ranked["status"] == "evidence_only", ranked
    assert "access-control@2026.1#003" in {hit["chunk_id"] for hit in ranked["evidence"]}
    chunks = {c.chunk_id: c for c in corpus[0]}
    assert all(hit["quote"] == chunks[hit["chunk_id"]].text for hit in ranked["evidence"])
    with pytest.raises(TypeError, match="aretrieve"):
        evidence.retrieve("实习生账号最长多久失效", AS_OF)


def test_0040_pg_upgrade_downgrade_reupgrade(database_url):
    migration = ScriptDirectory.from_config(Config(ROOT / "alembic.ini")).get_revision(
        "0040_policy_context_prefix"
    )
    assert migration.down_revision == "0039_procurement_budget_readback"
    engine = create_engine(database_url.replace("postgresql://", "postgresql+psycopg://", 1))
    try:
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            # Session-private shadow table: real DDL and existing row, no impact on shared data.
            conn.execute(text("CREATE TEMP TABLE policy_chunks (chunk_id text, body text)"))
            conn.execute(text("INSERT INTO policy_chunks VALUES ('old', 'original')"))
            for step in ("upgrade", "downgrade", "upgrade"):
                getattr(migration.module, step)()
                col = conn.execute(
                    text("""
                    SELECT attnotnull, atthasdef FROM pg_attribute
                    WHERE attrelid = 'pg_temp.policy_chunks'::regclass
                    AND attname = 'context_prefix' AND NOT attisdropped
                    """)
                ).one_or_none()
                if step == "upgrade":
                    assert col == (True, True)
                    assert (
                        conn.execute(text("SELECT context_prefix FROM policy_chunks")).scalar_one()
                        == ""
                    )
                else:
                    assert col is None
                assert (
                    conn.execute(text("SELECT body FROM policy_chunks")).scalar_one() == "original"
                )
    finally:
        engine.dispose()
