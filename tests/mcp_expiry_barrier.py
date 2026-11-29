"""Test-only synchronization inside the real provider's expiry effect transaction."""

import asyncio
import os
import time
from pathlib import Path

from apps.mockcorp import mcp_server
from core.access_lifecycle import expiry

original = expiry.provider_check


def check(*args, **kwargs):
    result = original(*args, **kwargs)
    if os.environ.get("CASEFLOW_MCP_DRY_RUN") == "true":
        return result
    root = Path(os.environ["CASEFLOW_TEST_EXPIRY_BARRIER"])
    root.with_suffix(".reached").write_text(
        "actual expiry transaction holds tenant and grant locks"
    )
    deadline = time.monotonic() + 12
    while not root.with_suffix(".release").exists():
        if time.monotonic() > deadline:
            raise RuntimeError("expiry test barrier timeout")
        time.sleep(0.02)
    return result


expiry.provider_check = check
if __name__ == "__main__":
    asyncio.run(mcp_server.main())
