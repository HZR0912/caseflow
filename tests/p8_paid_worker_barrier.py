"""Isolated fault only: stop the actual worker at an actual supplier/journal boundary."""

import asyncio
import logging
import os
import sys
from pathlib import Path

from core.jobs import worker
from core.tools.execution import ExecutionService
from core.tools.mcp_gateway import McpToolGateway


def main():
    assert "/caseflow_verify_" in os.environ["DATABASE_URL"]
    marker = Path(os.environ["CASEFLOW_P8_MARKER"])
    boundary = os.environ["CASEFLOW_P8_BOUNDARY"]
    if boundary == "order_1":
        original = McpToolGateway.call

        async def call(self, step, arguments, key, *, dry_run=False):
            if step.id == boundary and not dry_run:
                self.exit_after_commit = True
            result = await original(self, step, arguments, key, dry_run=dry_run)
            if step.id == boundary and not dry_run:
                assert result.outcome_unknown
                await asyncio.to_thread(
                    marker.write_text,
                    "supplier committed and exited without MCP response",
                    encoding="utf-8",
                )
                await asyncio.Future()
            return result

        McpToolGateway.call = call
    else:
        original = ExecutionService.save

        async def save(self, conn, journal):
            await original(self, conn, journal)
            if any(
                e["step_id"] == boundary and e["status"] == "succeeded" for e in journal["steps"]
            ):
                await asyncio.to_thread(
                    marker.write_text, "actual delivered seat receipt persisted", encoding="utf-8"
                )
                await asyncio.Future()

        ExecutionService.save = save
    worker.QUEUE = os.environ["CASEFLOW_P8_QUEUE"]
    logging.basicConfig(level=logging.INFO)
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
    with asyncio.Runner(loop_factory=factory) as runner:
        runner.run(worker.main())


if __name__ == "__main__":
    main()
