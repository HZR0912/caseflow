"""Real HTTP API; D9 fee fence and existing directory exception diagnostics only."""

import asyncio
import os
import sys

import uvicorn
from apps.api.assistant import run_model
from apps.api.main import app
from apps.api.settings import get_settings
from scripts.d9_budget import BudgetedModel

from tests import d8_api_process

assert d8_api_process.app is app
app.dependency_overrides[run_model] = lambda: BudgetedModel(get_settings())

if __name__ == "__main__":
    assert "/caseflow_verify_" in os.environ["DATABASE_URL"]
    port = next(
        int(os.environ[k])
        for k in ("CASEFLOW_D4_API_PORT", "CASEFLOW_D5_API_PORT", "CASEFLOW_D6_API_PORT")
        if os.environ.get(k)
    )
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port))
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
    with asyncio.Runner(loop_factory=factory) as runner:
        runner.run(server.serve())
