"""Real browser/API/OPA/PG/worker/supplier; only an explicitly labelled model double."""

import asyncio
import contextlib
import json
import shutil
import subprocess

import pytest

from tests.p5_browser_acceptance import ROOT
from tests.p7_browser_acceptance import ProcurementApplication
from tests.test_p0_p1_http_closure import closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


class D3Application(ProcurementApplication):
    async def start_api(self, label="api"):
        if self.env["CASEFLOW_D3_MODE"] == "structured":
            return await super().start_api(label)
        script = (
            "from tests.test_d3_assistant_integration import dynamic; "
            if self.env["CASEFLOW_D3_MODE"] == "test_model"
            else "from tests.d3_evidence_browser_model import evidence_model as dynamic; "
        )
        self.api = self.spawn(
            label,
            "import asyncio,sys,uvicorn; from apps.api.main import app; "
            "from apps.api.assistant import run_model; "
            "from tests.test_d3_assistant_integration import ScriptedModel; "
            + script
            + "app.dependency_overrides[run_model]=lambda:ScriptedModel(dynamic); "
            "factory=asyncio.SelectorEventLoop if sys.platform=='win32' "
            "else asyncio.new_event_loop; "
            "server=uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',"
            f"port={self.port},log_level='info')); "
            "runner=asyncio.Runner(loop_factory=factory); runner.run(server.serve())",
        )
        for _ in range(150):
            assert self.api.poll() is None, str(self.output)
            try:
                if (await self.client.get("/healthz")).status_code == 200:
                    return
            except Exception:
                pass
            await asyncio.sleep(0.1)
        raise AssertionError("D3 API startup timeout: " + str(self.output))


@pytest.mark.parametrize(
    "mode",
    [
        "structured",
        "test_model",
        "quote_valid",
        "quote_valid_cleared",
        "quote_mismatch",
        "incomplete",
    ],
)
async def test_real_pages_restore_without_replaying_model(procurement, mode):
    cleared_first = mode == "quote_valid_cleared"
    if cleared_first:
        mode = "quote_valid"
    if mode == "incomplete":
        from tests.test_d3_directory_integration import large_directory

        await large_directory(procurement)
    live = D3Application(procurement)
    live.env.update(CASEFLOW_D3_MODE=mode, ASSISTANT_MODEL_ENABLED="false")
    task = None
    before = procurement["store"].snapshot(procurement["tenant"])
    try:
        await live.start()
        output = live.output / ("d3-pages-" + mode)
        runtime = live.output / "browser-runtime"
        runtime.mkdir(exist_ok=True)

        async def restart():
            for _ in range(1200):
                if (output / "restart-request.json").exists():
                    live.stop(live.api)
                    live.stop(live.worker)
                    await live.start_api("api-restarted")
                    live.start_worker("worker-restarted")
                    (output / "restarted.json").write_text("{}", encoding="utf-8")
                    if mode == "quote_valid":
                        for _ in range(600):
                            if (output / "revoke-request.json").exists():
                                async with procurement["service"].connection() as conn:
                                    await conn.execute(
                                        "UPDATE org_members SET active=false "
                                        "WHERE tenant=%s AND id='emp'",
                                        (procurement["tenant"],),
                                    )
                                (output / "revoked.json").write_text("{}", encoding="utf-8")
                                return
                            await asyncio.sleep(0.1)
                        raise AssertionError("browser did not request revocation")
                    return
                await asyncio.sleep(0.1)
            raise AssertionError("browser did not request restart")

        task = asyncio.create_task(restart())
        result = await asyncio.to_thread(
            subprocess.run,
            [shutil.which("node"), str(ROOT / "scripts/d3_browser_acceptance.mjs")],
            env={
                **live.env,
                "CASEFLOW_D3_BROWSER": json.dumps(
                    {
                        "baseUrl": live.url,
                        "output": str(output),
                        "mode": mode,
                        "clearedFirst": cleared_first,
                    }
                ),
                "TMP": str(runtime),
                "TEMP": str(runtime),
            },
            cwd=ROOT,
            capture_output=True,
            encoding="utf-8",
            timeout=180,
        )
        (output / "stdout.log").write_text(result.stdout, encoding="utf-8")
        (output / "stderr.log").write_text(result.stderr, encoding="utf-8")
        assert result.returncode == 0, result.stderr + "\n" + str(output)
        await task
        assert (
            live.api.poll() is None and live.worker.poll() is None and live.supplier.poll() is None
        )
        assert procurement["store"].snapshot(procurement["tenant"]) == before
        print("D3 real page evidence:", output)
    finally:
        if task and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await live.close()
