"""C7: public policy search with real authorization, corpus and tool parity."""

from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
from apps.api import policies
from apps.api.assistant import conversations
from apps.api.main import lifespan
from apps.api.policies import corpus
from apps.api.settings import get_settings
from core.assistant.protocol import Search
from core.assistant.queries import ReadTools
from core.rag.embedder import HashingEmbedder
from core.rag.ingest import with_context_prefixes
from core.rag.store import PolicyStore
from fastapi import FastAPI, HTTPException
from starlette.requests import Request

from tests.test_d2_assistant_integration import new
from tests.test_p0_p1_http_closure import auth, closed, opa_server

__all__ = ["closed", "opa_server"]
pytestmark = pytest.mark.integration
URL = "/v1/policies/search"


async def search(c, query, who="emp"):
    return await c["client"].post(URL, json={"query": query}, headers=auth(who))


async def test_current_verified_excerpts_match_read_tool(closed):
    c = closed
    query = "采购金额分级"
    response = await search(c, query)
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert 1 <= len(items) <= 3
    chunks, docs = corpus()
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    for item in items:
        assert set(item) == {"chunk_id", "version", "citation", "quote", "char_start", "char_end"}
        hit = chunks[item["chunk_id"]]
        doc = docs[f"{hit.doc_key}@{item['version']}"]
        assert doc.effective_date <= today
        assert not doc.superseded_date or doc.superseded_date > today
        assert item["quote"] == doc.body[item["char_start"] : item["char_end"]]

    sid = await new(c)
    subject = c["subjects"]["emp"]
    request = Request({"type": "http", "app": c["api"]})
    tools = ReadTools(
        conversations(c["service"], subject, request), subject, sid, request, c["holder"][0]
    )
    result = await tools.call(Search(tool="policies", query=query), [])
    assert items == result["items"]


async def test_no_matches_and_query_boundaries(closed):
    for query in ("z", "z" * 200):
        response = await search(closed, query)
        assert response.status_code == 200
        assert response.json() == {"items": []}
    for query in ("", "z" * 201, "password=example"):
        assert (await search(closed, query)).status_code == 422


async def test_policy_read_required(closed):
    response = await search(closed, "采购", "service")
    assert response.status_code == 403
    assert response.json()["detail"]["policy"] == "caseflow.authz"


async def test_mismatched_source_returns_conflict_without_excerpts(closed, monkeypatch, tmp_path):
    source = next(policies.POLICIES.glob("*procurement*2026.3*.md"))
    header, metadata, contents = source.read_text(encoding="utf-8").split("---", 2)
    (tmp_path / source.name).write_text(f"{header}---{metadata}---\n\n{contents}", encoding="utf-8")
    monkeypatch.setattr(policies, "POLICIES", tmp_path)
    corpus.cache_clear()
    try:
        response = await search(closed, "采购金额分级")
        assert response.status_code == 409
        assert response.json() == {"detail": "policy_chunk_offset_mismatch"}
    finally:
        corpus.cache_clear()


@pytest.mark.parametrize(
    ("change", "detail"),
    [
        ("char_start = char_start + 1", "policy_chunk_offset_mismatch"),
        ("text = 'stale text'", "policy_quote_mismatch"),
    ],
)
async def test_mismatched_index_row_returns_conflict(closed, change, detail):
    query = "采购金额分级"
    first = (await search(closed, query)).json()["items"][0]["chunk_id"]
    async with closed["service"].connection() as conn:
        await conn.execute(f"UPDATE policy_chunks SET {change} WHERE chunk_id = %s", (first,))
    response = await search(closed, query)
    assert response.status_code == 409
    assert response.json() == {"detail": detail}


async def test_lifespan_does_not_ingest_and_online_recovers_without_restart(closed, monkeypatch):
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    async with closed["service"].connection() as conn:
        await conn.execute("TRUNCATE TABLE policy_chunks")
    app = FastAPI(lifespan=lifespan)
    app.include_router(policies.router)
    app.dependency_overrides[get_settings] = lambda: closed["holder"][0]
    async with app.router.lifespan_context(app):
        store = app.state.policy_store
        assert isinstance(store, PolicyStore) and store.embedder is None
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://caseflow"
        ) as client:
            empty = await search({"client": client}, "采购金额分级")
            assert (empty.status_code, empty.json()) == (503, {"detail": "policy_index_not_ready"})
            chunks, _ = corpus()
            assert await store.ingest(with_context_prefixes(list(chunks.values())), embed=False)
            restored = await search({"client": client}, "采购金额分级")
            assert restored.status_code == 200 and restored.json()["items"]
    assert app.state.policy_store is None
    with pytest.raises(HTTPException) as exc:
        await policies.verified_excerpts(
            "采购金额分级", closed["subjects"]["emp"], request=Request({"type": "http", "app": app})
        )
    assert (exc.value.status_code, exc.value.detail) == (503, "policy_index_not_ready")


async def test_missing_table_fails_search_and_read_tool_without_offline_fallback(closed):
    c = closed
    subject = c["subjects"]["emp"]
    sid = await new(c)
    request = Request({"type": "http", "app": c["api"]})
    tools = ReadTools(
        conversations(c["service"], subject, request), subject, sid, request, c["holder"][0]
    )
    query = "采购金额分级"
    original = c["api"].state.policy_store
    async with PolicyStore(original.url, table="absent_policy_chunks") as broken:
        c["api"].state.policy_store = broken
        try:
            response = await search(c, query)
            assert (response.status_code, response.json()) == (
                503,
                {"detail": "policy_store_unavailable"},
            )
            with pytest.raises(HTTPException) as exc:
                await tools.call(Search(tool="policies", query=query), [])
            assert (exc.value.status_code, exc.value.detail) == (503, "policy_store_unavailable")
            assert await policies.verified_excerpts(query, subject, request=request, offline=True)
        finally:
            c["api"].state.policy_store = original


async def test_vector_candidates_do_not_turn_unrelated_queries_into_evidence(closed):
    original = closed["api"].state.policy_store
    async with PolicyStore(original.url, HashingEmbedder()) as store:
        chunks, _ = corpus()
        await store.ingest(with_context_prefixes(list(chunks.values())))
        closed["api"].state.policy_store = store
        try:
            relevant = await search(closed, "采购金额分级")
            assert relevant.status_code == 200 and relevant.json()["items"]
            for query in ("月球轨道舱花卉摆放制度", "z", "z" * 200):
                response = await search(closed, query)
                assert (response.status_code, response.json()) == (200, {"items": []})
        finally:
            closed["api"].state.policy_store = original
