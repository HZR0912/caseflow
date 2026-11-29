"""P8 summary against persisted real inventory, without fabricated system fields."""

import pytest
from core.access_lifecycle.presentation import inventory_summary

from tests.test_asset_inventory_integration import assets, closed, collect, opa_server
from tests.test_p0_p1_http_closure import auth

pytestmark = pytest.mark.integration
__all__ = ["assets", "closed", "opa_server"]


async def projected(c, snapshot):
    # Exercise the read-only projection using the actual inventory snapshot contract.
    # No personnel state or snapshot is written outside its business service.
    row = {
        "tenant": c["tenant"],
        "person_id": snapshot["person_id"],
        "preparation": {"snapshot_id": snapshot["id"]},
    }
    async with c["service"].connection() as conn:
        result = await inventory_summary(conn, row, full_visibility=True)
        assert await inventory_summary(conn, row, full_visibility=False) == []
    assert {s["system"] for s in result} == {"identity", "code", "ticket", "money"}
    for item in result:
        source = snapshot["systems"][item["system"]]
        assert item["snapshot_id"] == snapshot["id"]
        assert item["version"] == source["version"]
        assert item["observed_at"] == source["observed_at"]
        assert item["count"] == (len(source["items"]) if source["complete"] else None)
    return {s["system"]: s for s in result}


async def test_inventory_summary_distinguishes_known_empty_forbidden_and_unknown(assets):
    c = assets
    before = c["store"].snapshot(c["tenant"])
    complete = await projected(c, await collect(c))
    assert all(s["status"] == "complete" for s in complete.values())
    restricted = await projected(c, await collect(c, "hr"))
    assert restricted["identity"]["status"] == "complete"
    assert all(restricted[s]["status"] == "forbidden" for s in ("code", "ticket", "money"))
    unknown = await projected(c, await collect(c, "peer", "peer"))
    assert all(s["status"] == "incomplete" and s["count"] is None for s in unknown.values())
    for system in ("identity", "code", "ticket", "money"):
        response = await c["client"].put(
            "/v1/assets/coverage",
            headers=auth("security"),
            json={
                "person_id": "peer",
                "system": system,
                "status": "confirmed_none",
                "expected_version": 0,
            },
        )
        assert response.status_code == 200, response.text
    empty = await projected(c, await collect(c, "peer", "peer"))
    assert all(s["status"] == "empty" and s["count"] == 0 for s in empty.values())
    assert c["store"].snapshot(c["tenant"]) == before


async def test_real_dependency_outage_never_projects_zero_assets(assets):
    c = assets
    original = c["holder"][0]
    # Genuine unavailable supplier policy endpoint; no intercepted success response.
    c["holder"][0] = original.model_copy(
        update={"opa_url": "http://127.0.0.1:1", "opa_timeout_s": 0.1}
    )
    try:
        result = await projected(c, await collect(c))
        assert all(s["status"] == "failed" and s["count"] is None for s in result.values())
    finally:
        c["holder"][0] = original
