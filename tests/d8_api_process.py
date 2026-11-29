"""Real API with optional D8 fee guard and authentic delayed-response barrier."""

import asyncio
import logging
import os
import sys

import uvicorn
from apps.api import auth
from apps.api.assistant import followup_model
from apps.api.main import app
from apps.api.settings import get_settings
from scripts.d8_budget import BudgetedFollowupModel

_directory_check = auth.check_directory_subject


async def diagnosed_directory_check(request, subject):
    try:
        return await _directory_check(request, subject)
    except Exception as exc:
        if getattr(exc, "status_code", None) == 503:
            cause = exc.__cause__
            logging.getLogger("d8.directory").error(
                "directory_read_failed cause=%s sqlstate=%s",
                type(cause).__name__,
                getattr(cause, "sqlstate", None),
            )
        raise


auth.check_directory_subject = diagnosed_directory_check

if os.environ.get("CASEFLOW_D8_REAL_MODEL") == "yes":
    app.dependency_overrides[followup_model] = lambda: BudgetedFollowupModel(get_settings())

if __name__ == "__main__":
    assert "/caseflow_verify_" in os.environ["DATABASE_URL"]
    port = int(os.environ["CASEFLOW_D8_API_PORT"])
    if os.environ.get("CASEFLOW_D8_DELAY_DIRECTORY"):
        from tests.p8_response_barrier import serve

        run = serve(port, os.environ["CASEFLOW_D8_DELAY_DIRECTORY"])
    else:
        run = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port)).serve()
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
    with asyncio.Runner(loop_factory=factory) as runner:
        runner.run(run)
