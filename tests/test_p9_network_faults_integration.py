"""Actual network timeout and policy outage, isolated resources unchanged."""

import asyncio
import socket

import httpx
import pytest

from tests.p7_browser_acceptance import ProcurementApplication
from tests.test_access_lifecycle_integration import body_for, dry, fixture
from tests.test_asset_inventory_integration import assets, closed, opa_server, receipt_count  # noqa: F401
from tests.test_p0_p1_http_closure import auth

pytestmark = pytest.mark.integration


async def test_real_inventory_timeout_persists_unknown_and_prevents_reclamation(assets):  # noqa: F811
    c = assets
    await fixture(c)
    live = ProcurementApplication(c)
    live.env["MOCKCORP_PROVIDER_GRANT_SECRET"] = live.env["PROVIDER_GRANT_SECRET"]
    try:
        await live.start_supplier()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        live.env["P9_INVENTORY_UPSTREAM"] = live.env["MOCKCORP_URL"]
        proxy = live.spawn(
            "inventory-timeout-proxy",
            "import uvicorn; uvicorn.run('tests.p9_inventory_fault_server:app',"
            f"host='127.0.0.1',port={port},log_level='info')",
        )
        async with httpx.AsyncClient(timeout=15, trust_env=False) as network:
            for _ in range(100):
                assert proxy.poll() is None
                try:
                    if (await network.get(f"http://127.0.0.1:{port}/healthz")).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.1)
            else:
                pytest.fail("fault proxy did not start")
            before = c["store"].snapshot(c["tenant"])
            receipts = receipt_count(c)
            c["inventory"].client = network
            c["inventory"].base_url = f"http://127.0.0.1:{port}"
            response = await c["client"].post(
                "/v1/assets/inventories",
                headers=auth("finance"),
                json={"person_id": "emp", "page_size": 2},
            )
            assert response.status_code == 200, response.text
            snapshot = response.json()
            assert snapshot["systems"]["ticket"]["status"] == "timeout"
            assert not snapshot["complete"] and not snapshot["usable_for_destructive_execution"]
            assert all(
                snapshot["systems"][system]["complete"] for system in ("identity", "code", "money")
            ), {
                name: (value["status"], value["unknown_reasons"])
                for name, value in snapshot["systems"].items()
            }
            blocked = await dry(c, await body_for(c, snapshot))
            assert not blocked["ready_for_approval"] and blocked["issues"]
            assert c["store"].snapshot(c["tenant"]) == before
            assert receipt_count(c) == receipts
            live.report(
                {
                    "result": "passed",
                    "inventory_id": snapshot["id"],
                    "fault": "real loopback proxy delays ticket beyond client timeout",
                    "supplier_receipts_before": receipts,
                    "supplier_receipts_after": receipts,
                    "business_writes": 0,
                    "MCP_claim": False,
                }
            )
    finally:
        await live.close()
