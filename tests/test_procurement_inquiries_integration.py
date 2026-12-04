"""T01-T03: isolated HTTP consultation with real PostgreSQL, OPA and MockCorp."""

import pytest
import pytest_asyncio
from core.policy.opa_client import PolicyClient

from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_completion_integration import purchased_unassigned
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration
URL = "/v1/assistant/inquiries"


@pytest_asyncio.fixture
async def inquiries(closed):
    from apps.api.procurement_inquiries import router

    api = closed["api"]
    if not any(getattr(route, "path", None) == URL for route in api.routes):
        api.include_router(router)
    calls = []

    async def capture(request):
        calls.append((request.method, request.url.path))

    closed["provider"].event_hooks["request"].append(capture)
    api.state.supplier_client = closed["provider"]
    return closed, calls


async def inquire(c, topic, text, who="emp", **context):
    return await c["client"].post(
        URL, headers=auth(who), json={"topic": topic, "text": text, **context}
    )


@pytest.mark.parametrize(
    ("sku", "text"),
    [
        ("design-seat", "预算说明里要列 design-seat 的费用，按一席算。"),
        ("ci-seat", "ci-seat 每席的费用是多少？"),
    ],
)
async def test_catalog_cost_question_uses_actual_catalog_and_only_reads(inquiries, sku, text):
    c, calls = inquiries
    catalog = await c["client"].get("/v1/procurement/catalog", headers=auth("emp"))
    item = next(i for i in catalog.json()["items"] if i["item_id"] == sku)
    calls.clear()
    before = c["store"].snapshot(c["tenant"])
    response = await inquire(c, "directory_price", text)
    answer = response.json()
    assert (answer["status"], answer["item"]["item_id"], answer["estimate_cents"]) == (
        "found",
        sku,
        item["unit_price_cents"],
    )
    assert calls == [("GET", "/v1/money/catalog")]
    assert c["store"].snapshot(c["tenant"]) == before
    cases = await c["client"].get("/v1/assistant/conversations", headers=auth("emp"))
    assert cases.json()["items"] == []


async def test_t01_continuous_catalog_estimate_never_creates_a_quote_or_case(inquiries):
    c, supplier_calls = inquiries
    headers = auth("emp")
    read_paths = ("/v1/assistant/conversations", "/v1/procurement/requests")
    before = [await c["client"].get(path, headers=headers) for path in read_paths]
    assert all(response.status_code == 200 for response in before)
    supplier_before = c["store"].snapshot(c["tenant"])
    first = await inquire(c, "directory_price", "只问 ci-seat 多少钱，不买")
    assert first.status_code == 200, first.text
    assert first.json() == {
        "topic": "directory_price",
        "status": "found",
        "next_action": "none",
        "item": {"item_id": "ci-seat", "name": "持续集成席位"},
        "quantity": 1,
        "unit_price_cents": 5500,
        "estimate_cents": 5500,
        "currency": "CNY",
    }
    second = await inquire(
        c, "directory_price", "那两席呢", item_id=first.json()["item"]["item_id"]
    )
    assert second.status_code == 200, second.text
    assert second.json() == {**first.json(), "quantity": 2, "estimate_cents": 11000}
    assert supplier_calls == [("GET", "/v1/money/catalog")] * 2
    assert c["store"].snapshot(c["tenant"]) == supplier_before
    after = [await c["client"].get(path, headers=headers) for path in read_paths]
    assert [r.json() for r in after] == [r.json() for r in before]


async def test_t02_reusable_license_uses_current_identity_scope(inquiries, procurement):
    c, supplier_calls = inquiries
    await purchased_unassigned(procurement)
    supplier_calls.clear()
    before = c["store"].snapshot(c["tenant"])
    for who, status in (("emp", "found"), ("back_emp", "empty"), ("intern", "denied")):
        response = await inquire(c, "reusable_license", "ci-seat 有空席吗", who, item_id="ci-seat")
        assert response.status_code == 200, response.text
        expected = {"topic": "reusable_license", "status": status, "next_action": "none"}
        if status == "found":
            expected["items"] = [{"item_id": "ci-seat", "available": 2}]
        assert response.json() == expected
    assert supplier_calls == []
    assert c["store"].snapshot(c["tenant"]) == before


async def test_t02_missing_order_evidence_is_incomplete_for_both_consumers(inquiries, procurement):
    c, _ = inquiries
    _, order_id = await purchased_unassigned(procurement)
    async with c["service"].connection() as conn:
        # Inject incomplete evidence in the isolated database, after a real purchase.
        await conn.execute(
            "UPDATE mockcorp_state SET state = state #- %s WHERE tenant = %s",
            (["orders", order_id], c["tenant"]),
        )
    response = await inquire(c, "reusable_license", "ci-seat 有空席吗", item_id="ci-seat")
    assert response.json() == {
        "topic": "reusable_license",
        "status": "incomplete",
        "next_action": "ask",
    }
    source = await c["client"].get("/v1/procurement/available-licenses", headers=auth("emp"))
    assert source.status_code == 200, source.text
    assert source.json() == {"items": [], "complete": False}


async def test_t02_policy_outage_is_unavailable_and_not_empty_or_denied(inquiries):
    c, calls = inquiries
    original = c["service"].policy
    broken = PolicyClient(base_url="http://127.0.0.1:1", timeout=0.2)
    c["service"].policy = broken
    try:
        response = await inquire(c, "reusable_license", "ci-seat 有空席吗", item_id="ci-seat")
        assert response.json() == {
            "topic": "reusable_license",
            "status": "unavailable",
            "next_action": "none",
        }
        assert calls == []
    finally:
        c["service"].policy = original
        await broken.aclose()


async def test_t03_procurement_policy_returns_verified_relevant_excerpt_only(inquiries):
    c, supplier_calls = inquiries
    response = await inquire(c, "policy", "买软件正好五千元，还需要财务签字吗？")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "found", body
    assert body["approval_threshold"] == {
        "threshold_cents": 500000,
        "policy_version": "procurement-threshold@default-500000-v1",
    }
    excerpt = body["items"][0]
    assert excerpt["chunk_id"] == "procurement-seat@2026.3#002"
    assert "达到或超过阈值" in excerpt["quote"]
    source = await c["client"].post(
        "/v1/policies/chunk",
        headers=auth("emp"),
        json={"chunk_id": excerpt["chunk_id"], "quote": excerpt["quote"]},
    )
    assert source.status_code == 200, source.text
    assert source.json()["body"][excerpt["char_start"] : excerpt["char_end"]] == excerpt["quote"]
    irrelevant = await inquire(c, "policy", "月球轨道舱花卉摆放制度")
    assert irrelevant.json() == {"topic": "policy", "status": "empty", "next_action": "none"}
    conventional = await c["client"].post(
        "/v1/policies/search", headers=auth("emp"), json={"query": "差旅住宿报销"}
    )
    assert conventional.status_code == 200
    assert conventional.json()["items"][0]["chunk_id"].startswith("travel-expense@")
    assert supplier_calls == []


async def test_policy_inquiry_is_stateless_and_never_returns_excerpts_when_denied(inquiries):
    c, calls = inquiries
    query = "买软件正好五千元，还需要财务签字吗？"
    denied = await inquire(c, "policy", query, "service")
    assert denied.status_code == 200, denied.text
    assert denied.json() == {"topic": "policy", "status": "denied", "next_action": "none"}
    no_history = await inquire(c, "policy", "超了呢？")
    assert no_history.json() == {"topic": "policy", "status": "empty", "next_action": "none"}
    assert (await inquire(c, "policy", "超了呢？", history=[query])).status_code == 422
    refund = await inquire(c, "policy", "软件席位已经开通，什么时候可以申请退款？")
    assert refund.json()["status"] == "found", refund.text
    assert "approval_threshold" not in refund.json()
    assert calls == []


async def test_policy_inquiry_distinguishes_empty_index_and_closed_pool_from_no_match(inquiries):
    from apps.api.policies import corpus
    from core.rag.ingest import with_context_prefixes

    c, calls = inquiries
    query = "买软件正好五千元，还需要财务签字吗？"
    store = c["api"].state.policy_store
    async with c["service"].connection() as conn:
        await conn.execute("TRUNCATE TABLE policy_chunks")
    unavailable = {"topic": "policy", "status": "unavailable", "next_action": "none"}
    response = await inquire(c, "policy", query)
    assert (response.status_code, response.json()) == (200, unavailable)
    chunks, _ = corpus()
    assert await store.ingest(with_context_prefixes(list(chunks.values())), embed=False)
    assert (await inquire(c, "policy", query)).json()["status"] == "found"
    await store.close()
    response = await inquire(c, "policy", query)
    assert (response.status_code, response.json()) == (200, unavailable)
    assert calls == []
