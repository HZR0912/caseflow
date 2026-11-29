"""Unpaid actual transport timing: preserve the fixed eight-second assistant tool limit."""

import json
import time

import pytest

from tests.d6_model_browser import ModelApplication
from tests.p5_browser_acceptance import LiveApplication
from tests.test_asset_inventory_integration import closed, opa_server
from tests.test_d6_personnel_integration import setup
from tests.test_p0_p1_http_closure import auth

__all__ = ["closed", "opa_server"]
pytestmark = pytest.mark.integration


async def test_actual_inventory_transport_timing(closed):
    c = closed
    await setup(c, "role_change")
    timings = []
    for transport in ("mcp_stdio", "http"):
        live = (
            LiveApplication(c, "d6-transport-mcp")
            if transport == "mcp_stdio"
            else (ModelApplication(c, "d6-transport-http"))
        )
        live.env["ASSISTANT_MODEL_ENABLED"] = "false"
        try:
            if transport == "http":
                await live.start_supplier()
            await live.start_api()
            started = time.perf_counter()
            response = await live.client.post(
                "/v1/assets/inventories", headers=auth("hr"), json=dict(person_id="emp")
            )
            elapsed = time.perf_counter() - started
            assert response.status_code == 200, response.text
            result = response.json()
            timings.append(dict(transport=transport, seconds=elapsed, result=result))
            live.report(
                dict(result="measured", transport=transport, seconds=elapsed, inventory=result)
            )
            if transport == "http":
                assert elapsed < 8 and result["complete"], timings
        finally:
            await live.close()
    target = live.output / "comparison.json"
    target.write_text(json.dumps(timings, indent=2), encoding="utf-8")
