"""Opt-in real-browser rehearsal; run only via scripts.verify_integration."""

import asyncio
import json
import os
import shutil
import subprocess

import pytest

from tests.p7_browser_acceptance import ProcurementApplication
from tests.p8_browser_acceptance import (
    test_real_page_partial_procurement_correction_retains_paid_seat as correction_scenario,
)
from tests.test_p0_p1_http_closure import closed, opa_server  # noqa: F401
from tests.test_p7_procurement_integration import procurement  # noqa: F401

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("repeat", range(3))
async def test_repeated_two_line_purchase_and_remaining_delivery(procurement, repeat):  # noqa: F811
    await correction_scenario(procurement)


async def test_serial_and_concurrent_two_line_quotes(procurement):  # noqa: F811
    live = ProcurementApplication(procurement)
    try:
        await live.start()
        before = procurement["store"].snapshot(procurement["tenant"])
        config = {"baseUrl": live.url, "output": str(live.output / "quote-stability")}
        runtime = live.output / "browser-runtime"
        runtime.mkdir(exist_ok=True)
        result = await asyncio.to_thread(
            subprocess.run,
            [shutil.which("node"), "scripts/p9_quote_stability.mjs"],
            env={
                **live.env,
                "CASEFLOW_QUOTE_PROBE": json.dumps(config),
                "TMP": str(runtime),
                "TEMP": str(runtime),
            },
            capture_output=True,
            encoding="utf-8",
            timeout=240,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        after = procurement["store"].snapshot(procurement["tenant"])
        report = json.loads(
            (live.output / "quote-stability/quote-stability.json").read_text(encoding="utf-8")
        )
        live.report({"quotes": report, "supplier_state_unchanged": after == before})
        assert after == before, "Obtaining quotes must not create any supplier business effects"
        assert result.returncode == 0, result.stderr + result.stdout + str(live.output)
        assert report["status"] == "passed" and report["summary"]["passed"] == 14
    finally:
        await live.close()
