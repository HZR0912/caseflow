"""Explicit stream/session doubles for late-notification ownership, not MCP evidence."""

from contextlib import asynccontextmanager

import anyio
import pytest
from core.tools import mcp_gateway


@pytest.mark.parametrize("fail", [False, True])
async def test_stdio_tail_keeps_receiver_until_transport_shutdown(monkeypatch, fail):
    received = []

    @asynccontextmanager
    async def transport(_params):
        sender, reader = anyio.create_memory_object_stream(0)
        outgoing, sink = anyio.create_memory_object_stream(0)
        async with sender, reader, outgoing, sink:
            yield reader, outgoing
            # The real SDK stdout task forwards messages during transport exit.
            await sender.send("late notification after session exit")
            received.append("shutdown_forwarded")

    class Session:
        def __init__(self, reader, writer, **kwargs):
            self.reader = reader

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            await self.reader.aclose()

    monkeypatch.setattr(mcp_gateway, "stdio_client", transport)
    monkeypatch.setattr(mcp_gateway, "ClientSession", Session)

    async def operation():
        async with mcp_gateway._session(None):
            received.append("session_active")
            if fail:
                raise RuntimeError("explicit_operation_failure")

    if fail:
        with pytest.raises(BaseExceptionGroup) as error:
            await operation()
        assert "explicit_operation_failure" in str(error.value.exceptions[0])
    else:
        await operation()
        assert received == ["session_active", "shutdown_forwarded"]


async def test_shutdown_transport_failure_is_not_suppressed(monkeypatch):
    @asynccontextmanager
    async def broken(_params):
        raise OSError("explicit_transport_failure")
        yield  # pragma: no cover

    monkeypatch.setattr(mcp_gateway, "stdio_client", broken)
    with pytest.raises(ExceptionGroup) as error:
        async with mcp_gateway._session(None):
            pytest.fail("failed transport must not yield a session")
    assert isinstance(error.value.exceptions[0], OSError)
