"""制度原文回看端点：授权、区间校验、防篡改。

不连 OPA：用假策略客户端固定返回 allow，验证的是端点自身的契约。
同意/拒绝分支各覆盖一次，确保"授权走策略层"这件事真的接上了。
"""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest
from apps.api.main import app
from apps.api.settings import get_settings
from fastapi.testclient import TestClient

pytestmark = pytest.mark.usefixtures("unit_identity_directory")

TOKEN = "policies-test-token"


def credential(token: str, role: str = "employee") -> dict:
    return {
        "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
        "user_id": "u_policy",
        "role": role,
        "tenant": "acme",
    }


class FakePolicy:
    def __init__(self, allow: bool = True):
        self.allow = allow

    async def authorize(self, query):
        return SimpleNamespace(
            allow=self.allow,
            reason="allowed_by_role" if self.allow else "role_not_permitted",
            degraded=False,
        )


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AUTH_CREDENTIALS", json.dumps([credential(TOKEN)]))
    get_settings.cache_clear()
    with TestClient(app) as test_client:
        # lifespan 会在启动时把 state.policy 换成连 OPA 的 PolicyClient，
        # 所以替身必须在启动之后装进去；退出前还原，让 lifespan 正常关闭真客户端。
        real_policy = app.state.policy
        app.state.policy = FakePolicy()
        try:
            yield test_client
        finally:
            app.state.policy = real_policy
    get_settings.cache_clear()


def post(client, **body):
    return client.post(
        "/v1/policies/chunk",
        json=body,
        headers={"Authorization": "Bearer " + TOKEN},
    )


def first_chunk():
    from apps.api.policies import corpus

    corpus.cache_clear()
    chunks, _ = corpus()
    return next(iter(chunks.values()))


def test_returns_whole_body_and_verified_span(client):
    chunk = first_chunk()
    response = post(client, chunk_id=chunk.chunk_id, quote=chunk.text)
    assert response.status_code == 200
    body = response.json()
    assert body["chunk_id"] == chunk.chunk_id
    assert body["quote"] == chunk.text
    # 返回的是整篇正文，前端据此切片高亮
    assert body["body"][body["char_start"] : body["char_end"]] == chunk.text
    assert body["version"] == chunk.version
    assert body["effective_date"]


def test_rejects_a_forged_quote(client):
    chunk = first_chunk()
    response = post(client, chunk_id=chunk.chunk_id, quote="编造的引文")
    assert response.status_code == 409
    assert response.json()["detail"] == "policy_quote_mismatch"


def test_rejects_unknown_and_malformed_ids(client):
    assert post(client, chunk_id="nope").status_code == 422
    assert post(client, chunk_id="travel-expense@2026.1#999").status_code == 404


def test_requires_policy_read_permission(client, monkeypatch):
    app.state.policy = FakePolicy(allow=False)
    chunk = first_chunk()
    response = post(client, chunk_id=chunk.chunk_id, quote=chunk.text)
    assert response.status_code == 403
    assert response.json()["detail"]["reason"] == "role_not_permitted"
