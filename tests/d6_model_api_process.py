"""Real local HTTP API with the same persistent D6 fee ledger as ASGI samples."""

import asyncio
import os
import sys

import uvicorn
from apps.api.assistant import run_model
from apps.api.main import app
from apps.api.settings import get_settings
from scripts.d6_budget import BudgetedModel

app.dependency_overrides[run_model] = lambda: BudgetedModel(get_settings())
if os.environ.get("CASEFLOW_D6_SCRIPTED_MODEL") == "yes":
    import re

    from tests.test_d3_assistant_integration import ScriptedModel
    from tests.test_d6_personnel_integration import script

    def scripted(context):
        value = script(context)
        if value.get("personnel_goal", {}).get("expires_text"):
            value["personnel_goal"]["expires_text"] = re.search(
                r"\d+分钟后", context["user"]["content"]
            )[0]
        return value

    app.dependency_overrides[run_model] = lambda: ScriptedModel(scripted)

if __name__ == "__main__":
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=int(os.environ["CASEFLOW_D6_API_PORT"]))
    )
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
    with asyncio.Runner(loop_factory=factory) as runner:
        runner.run(server.serve())
