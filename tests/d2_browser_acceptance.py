"""D2 real page persistence across API/worker restart; no response replacement."""

import asyncio
import contextlib
import json
import shutil
import subprocess

import pytest

from tests.p5_browser_acceptance import ROOT
from tests.p7_browser_acceptance import ProcurementApplication
from tests.test_p0_p1_http_closure import closed, opa_server  # noqa: F401
from tests.test_p7_procurement_integration import procurement  # noqa: F401

pytestmark = pytest.mark.integration


async def test_persistent_conversation_real_pages_and_process_restart(procurement):  # noqa: F811
    live = ProcurementApplication(procurement)
    task = None
    try:
        await live.start()
        output = live.output / "d2-pages"
        runtime = live.output / "browser-runtime"
        runtime.mkdir(exist_ok=True)

        async def restart():
            for _ in range(1800):
                if (output / "restart-request.json").exists():
                    live.stop(live.api)
                    live.stop(live.worker)
                    await live.start_api("api-restarted")
                    live.start_worker("worker-restarted")
                    (output / "restarted.json").write_text('{"restarted":true}', encoding="utf-8")
                    return
                await asyncio.sleep(0.1)
            raise AssertionError("browser did not request restart")

        task = asyncio.create_task(restart())
        result = await asyncio.to_thread(
            subprocess.run,
            [shutil.which("node"), str(ROOT / "scripts/d2_browser_acceptance.mjs")],
            env={
                **live.env,
                "CASEFLOW_D2_BROWSER": json.dumps({"baseUrl": live.url, "output": str(output)}),
                "TMP": str(runtime),
                "TEMP": str(runtime),
            },
            cwd=ROOT,
            capture_output=True,
            encoding="utf-8",
            timeout=240,
        )
        (output / "stdout.log").write_text(result.stdout, encoding="utf-8")
        (output / "stderr.log").write_text(result.stderr, encoding="utf-8")
        assert result.returncode == 0, result.stderr + "\n" + str(output)
        await task
        assert (
            live.api.poll() is None and live.worker.poll() is None and live.supplier.poll() is None
        )
        async with procurement["service"].connection() as conn:
            count = await (
                await conn.execute(
                    "SELECT count(*) AS n FROM personnel_requests WHERE tenant=%s",
                    (procurement["tenant"],),
                )
            ).fetchone()
        assert count["n"] == 1
        print("D2 real page evidence:", output)
    finally:
        if task and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await live.close()
