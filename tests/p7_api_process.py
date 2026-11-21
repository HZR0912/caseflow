"""Test-only API process barriers at P7 operation transaction boundaries."""

import asyncio
import os
import sys
from pathlib import Path

import uvicorn


async def main():
    assert "/caseflow_verify_" in os.environ["DATABASE_URL"]
    from apps.api.main import app
    from core.graph.approval_service import ApprovalService
    from core.procurement import operations

    mode = os.environ["CASEFLOW_P7_API_MODE"]
    marker = Path(os.environ["CASEFLOW_P7_API_MARKER"])
    expected_request_id = os.environ["CASEFLOW_P7_API_REQUEST_ID"]

    if mode == "before_commit":
        original = operations.link

        async def pause_after_link(*args, **kwargs):
            await original(*args, **kwargs)
            await asyncio.to_thread(
                marker.write_text, "linked_inside_open_transaction", encoding="utf-8"
            )
            await asyncio.Future()

        operations.link = pause_after_link
    elif mode == "after_commit":
        original = ApprovalService.drive

        async def pause_before_first_drive(self, conn, graph, row):
            if row["id"] == expected_request_id:
                await asyncio.to_thread(
                    marker.write_text, "operation_committed_before_response", encoding="utf-8"
                )
                await asyncio.Future()
            return await original(self, conn, graph, row)

        ApprovalService.drive = pause_before_first_drive
    else:
        raise ValueError("unknown process barrier")

    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=int(os.environ["CASEFLOW_P7_API_PORT"]), log_level="warning"
        )
    )
    await server.serve()


if __name__ == "__main__":
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
    with asyncio.Runner(loop_factory=factory) as runner:
        runner.run(main())
