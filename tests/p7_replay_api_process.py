"""Real API process with a file-backed request-date clock for browser acceptance."""

import asyncio
import json
import os
import sys
from datetime import date
from pathlib import Path

import core.graph.requests as request_models
import uvicorn
from core.graph.approval_service import ApprovalService


class PinnedDate(date):
    @classmethod
    def today(cls):
        return date.fromisoformat(
            Path(os.environ["CASEFLOW_P7_REQUEST_DATE_FILE"]).read_text(encoding="utf-8").strip()
        )


request_models.date = PinnedDate

commit_marker = os.getenv("CASEFLOW_P7_COMMIT_MARKER")
if commit_marker:
    original_drive = ApprovalService.drive

    async def pause_after_initial_commit(self, conn, graph, row):
        marker = Path(commit_marker)
        if row.get("workflow_version") == 2 and not await asyncio.to_thread(marker.exists):
            await asyncio.to_thread(
                marker.write_text,
                json.dumps({"id": row["id"], "plan_hash": row["plan_hash"]}),
                encoding="utf-8",
            )
            await asyncio.Future()
        return await original_drive(self, conn, graph, row)

    ApprovalService.drive = pause_after_initial_commit


async def main():
    from apps.api.main import app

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
