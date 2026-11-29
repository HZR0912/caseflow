"""Run via scripts.verify_integration, with the production web bundle built."""

import asyncio
import json
import shutil
import subprocess
from uuid import uuid4

import pytest

from tests.p7_browser_acceptance import ROOT, ProcurementApplication
from tests.p9_demo_session import verify_demo_startup_probe
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def test_preview_response_loss_and_two_tab_conflict(procurement):
    live = ProcurementApplication(procurement)
    store, tenant = procurement["store"], procurement["tenant"]
    initial = store.snapshot(tenant)
    try:
        await live.start()
        await verify_demo_startup_probe(live.client, store, tenant)
        created = await live.client.post(
            "/v1/assistant/conversations",
            headers={**auth("emp"), "Idempotency-Key": str(uuid4())},
            json={"business_type": "procurement"},
        )
        created.raise_for_status()
        sid = created.json()["id"]
        runtime = live.output / "browser-runtime"
        runtime.mkdir()
        await asyncio.to_thread(
            subprocess.run,
            [shutil.which("node"), "scripts/p0_procurement_browser.mjs", live.url, sid],
            cwd=ROOT,
            env={**live.env, "TMP": str(runtime), "TEMP": str(runtime)},
            check=True,
            timeout=120,
        )
        result = await live.client.get(f"/v1/assistant/conversations/{sid}", headers=auth("emp"))
        result.raise_for_status()
        view = result.json()
        assert [t["version"] for t in view["turns"]] == [1, 2, 4]
        assert view["version"] == 4 and len(view["proposals"]) == 1
        assert view["submissions"] == [] and store.snapshot(tenant) == initial
        print(json.dumps({"turn_versions": [1, 2, 4], "proposals": 1, "supplier_delta": 0}))
    finally:
        await live.close()
