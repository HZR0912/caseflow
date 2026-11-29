"""Real local API with the D5 cumulative external fee fence around its configured model."""

import asyncio
import os
import sys

import uvicorn
from apps.api.assistant import run_model
from apps.api.main import app
from apps.api.settings import get_settings
from scripts.d5_budget import BudgetedModel

app.dependency_overrides[run_model] = lambda: BudgetedModel(get_settings())

if __name__ == "__main__":
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=int(os.environ["CASEFLOW_D5_API_PORT"]))
    )
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
    with asyncio.Runner(loop_factory=factory) as runner:
        runner.run(server.serve())
