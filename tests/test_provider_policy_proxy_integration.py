"""Regression test: provider-side OPA policy checks must ignore HTTP_PROXY env vars."""

from __future__ import annotations

import pytest

from tests.test_asset_inventory_integration import assets, collect  # noqa: F401
from tests.test_p0_p1_http_closure import closed, opa_server  # noqa: F401

pytestmark = pytest.mark.integration


async def test_inventory_policy_check_ignores_environment_proxy(assets, monkeypatch):  # noqa: F811
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    result = await collect(assets)
    assert result["complete"] is True, result
    assert result["status"] == "complete", result
