"""C7: public policy search with real authorization, corpus and tool parity."""

from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from apps.api.assistant import conversations
from apps.api.policies import corpus
from core.assistant.protocol import Search
from core.assistant.queries import ReadTools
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


async def test_mismatched_source_returns_conflict_without_excerpts(closed, monkeypatch):
    from apps.api import policies

    chunks, docs = corpus()
    changed_docs = {key: replace(doc, body="") for key, doc in docs.items()}
    monkeypatch.setattr(policies, "corpus", lambda: (chunks, changed_docs))
    response = await search(closed, "采购金额分级")
    assert response.status_code == 409
    assert response.json() == {"detail": "policy_chunk_offset_mismatch"}
