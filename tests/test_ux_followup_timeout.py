"""Offline regression tests for the follow-up explanation deadline."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from core.assistant import followup_model


@pytest.mark.parametrize(("configured", "expected"), [(None, 14), (5, 14), (30, 32), (90, 62)])
async def test_followup_timeout_includes_transport_grace(monkeypatch, configured, expected):
    timeout = Mock(return_value=nullcontext())
    monkeypatch.setattr(followup_model, "asyncio", SimpleNamespace(timeout=timeout))
    model = SimpleNamespace(
        readiness=lambda: None,
        paid=False,
        complete=AsyncMock(side_effect=httpx.ReadTimeout("offline timeout")),
    )
    if configured is not None:
        model.provider = SimpleNamespace(timeout_s=configured)
    conn = SimpleNamespace(
        transaction=nullcontext,
        execute=AsyncMock(return_value=SimpleNamespace(fetchone=AsyncMock(return_value=None))),
    )
    conversations = SimpleNamespace(
        approvals=SimpleNamespace(connection=lambda: nullcontext(conn)),
        row=AsyncMock(),
        seal=Mock(),
    )
    explanations = followup_model.Explanations(
        conversations, model, SimpleNamespace(assistant_round_usd=0)
    )
    version = "a" * 64
    explanations.followup.facts = AsyncMock(return_value=({"business": {}}, version, None))

    result = await explanations.explain("subject", "session", "approval", "request", "key", version)

    timeout.assert_called_once_with(expected)
    model.complete.assert_awaited_once()
    assert result["error_type"] == "ReadTimeout"
