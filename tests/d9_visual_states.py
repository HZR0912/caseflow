"""Real empty/denied/error pages and a delayed authentic response at all v2 sizes."""

import asyncio
import json
import os
import shutil
import subprocess

import pytest

from tests.p5_browser_acceptance import ROOT
from tests.p7_browser_acceptance import ProcurementApplication
from tests.test_p0_p1_http_closure import closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def test_real_visual_loading_empty_denied_error(procurement):
    class DelayedApplication(ProcurementApplication):
        def spawn(self, label, code):
            if label == "api":
                code = (
                    "import asyncio,sys; from tests.p8_response_barrier import serve; "
                    "factory=asyncio.SelectorEventLoop if sys.platform=='win32' "
                    "else asyncio.new_event_loop; runner=asyncio.Runner(loop_factory=factory); "
                    f"runner.run(serve({self.port},{str(self.output)!r}))"
                )
            return super().spawn(label, code)

    live = DelayedApplication(procurement)
    (live.output / "target-path").write_text("/v1/approval-requests/identity", encoding="utf-8")
    before = procurement["store"].snapshot(procurement["tenant"])
    try:
        await live.start()
        output = live.output / "visual-states"
        result = await asyncio.to_thread(
            subprocess.run,
            [shutil.which("node"), "scripts/d9_visual_states.mjs"],
            cwd=ROOT,
            env={
                **live.env,
                "CASEFLOW_D9_VISUAL": json.dumps(
                    dict(baseUrl=live.url, output=str(output), barrier=str(live.output))
                ),
            },
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=180,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        (live.output / "visual.stdout.log").write_text(result.stdout, encoding="utf-8")
        (live.output / "visual.stderr.log").write_text(result.stderr, encoding="utf-8")
        assert result.returncode == 0, result.stderr + str(live.output)
        captured = json.loads((live.output / "captured.json").read_text())
        sent = json.loads((live.output / "sent.json").read_text())
        assert sent == captured and captured["status"] == 200
        assert procurement["store"].snapshot(procurement["tenant"]) == before
        live.report(
            dict(
                page=json.loads((output / "network-and-result.json").read_text()),
                captured=captured,
                sent=sent,
                supplier_state_unchanged=True,
            )
        )
    finally:
        (live.output / "release").write_text("cleanup release", encoding="utf-8")
        await live.close()
