"""Test-only MCP host: pause the real write transaction after restoration validation."""

import asyncio
import os
import time
from pathlib import Path

from apps.mockcorp import asset_operations, mcp_server

original = asset_operations.frozen_restoration


async def barrier(*args, **kwargs):
    result = await original(*args, **kwargs)
    root = Path(os.environ["CASEFLOW_TEST_SCOPE_BARRIER"])
    root.with_suffix(".reached").write_text("validated in supplier write transaction")
    deadline = time.monotonic() + 15
    while not root.with_suffix(".release").exists():
        if time.monotonic() > deadline:
            raise RuntimeError("test barrier timed out")
        await asyncio.sleep(0.02)
    return result


original_transact = mcp_server.PostgresStore.transact


def before_transaction(self, *args, **kwargs):
    root = Path(os.environ["CASEFLOW_TEST_SCOPE_BARRIER"])
    root.with_suffix(".reached").write_text("provider precheck passed; before transaction")
    deadline = time.monotonic() + 15
    while not root.with_suffix(".release").exists():
        if time.monotonic() > deadline:
            raise RuntimeError("test barrier timed out")
        time.sleep(0.02)
    return original_transact(self, *args, **kwargs)


if os.environ.get("CASEFLOW_TEST_SCOPE_MODE") == "before_transaction":
    mcp_server.PostgresStore.transact = before_transaction
else:
    asset_operations.frozen_restoration = barrier
if __name__ == "__main__":
    asyncio.run(mcp_server.main())
