"""No network: spy on constructors and route requests through MockTransport."""

import asyncio

import httpx
import pytest
from apps.api.settings import Settings
from core.assistant.model import ConfiguredModel
from core.graph.investigation_subgraph import _Bridge
from core.rag.embedder import DashScopeEmbedder


@pytest.fixture(autouse=True)
def proxy_environment(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "")


def model_settings():
    return Settings(
        _env_file=None,
        assistant_model_enabled=True,
        assistant_budget_id="",
        assistant_budget_unlimited=True,
        assistant_round_usd=1,
        planning_providers=[
            dict(
                name="synthetic",
                model="synthetic",
                base_url="https://invalid.test/v1",
                api_key="synthetic-only",
                input_usd_per_million=0,
                output_usd_per_million=0,
                timeout_s=7,
            )
        ],
    )


async def complete(path, client=None):
    model = ConfiguredModel(model_settings(), client)
    if path == "assistant":
        return (await model.complete({})).content
    bridge = _Bridge(model, None, 1, asyncio.get_running_loop().time() + 30)
    return (await bridge.complete([], {}, None, emit=True))["content"]


@pytest.mark.parametrize("path", ["assistant", "investigation"])
@pytest.mark.parametrize("injected", [False, True])
async def test_model_client_policy(monkeypatch, path, injected):
    requests = []
    created = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "{}"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            },
        )

    transport = httpx.MockTransport(handler)
    original = httpx.AsyncClient

    def constructor(**kwargs):
        assert not injected
        assert kwargs == {"follow_redirects": False, "trust_env": False}
        client = original(transport=transport, **kwargs)
        created.append(client)
        return client

    monkeypatch.setattr(httpx, "AsyncClient", constructor)
    if injected:
        async with original(transport=transport, trust_env=True) as client:
            assert await complete(path, client) == "{}"
            assert client.trust_env and not client.is_closed
        assert not created
    else:
        assert await complete(path) == "{}"
        assert len(created) == 1 and created[0].is_closed
    assert len(requests) == 1
    assert requests[0].url.path == "/v1/chat/completions"
    assert requests[0].extensions["timeout"]["read"] == 7


def test_embedder_client_policy(monkeypatch):
    original = httpx.Client
    created = []

    def handler(request):
        assert request.url.path == "/v1/embeddings"
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0]}]})

    def constructor(**kwargs):
        assert kwargs["trust_env"] is False
        assert kwargs.get("verify", True) is True
        assert kwargs.get("follow_redirects", False) is False
        assert kwargs["timeout"] == 7
        client = original(transport=httpx.MockTransport(handler), **kwargs)
        created.append(client)
        return client

    monkeypatch.setattr(httpx, "Client", constructor)
    embedder = DashScopeEmbedder("synthetic-only", "https://invalid.test/v1", timeout=7)
    try:
        assert embedder.embed(["test"]) == [[1.0]]
    finally:
        embedder.close()
    assert len(created) == 1 and created[0].is_closed
