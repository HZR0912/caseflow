"""Real provider instance replacement for every supported parent-resource family."""

import pytest

from tests.test_asset_inventory_integration import assets, closed, opa_server  # noqa: F401
from tests.test_mcp_asset_versions_integration import external_edit
from tests.test_p0_p1_http_closure import auth
from tests.test_parent_instance_integration import parent, source

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("path", ["member", "owner", "ticket", "money", "identity"])
async def test_recreated_parent_is_not_the_original_instance(assets, path):  # noqa: F811
    c = assets
    foundation, restore = await source(c, path)
    collection, rid = (
        ("users", c["asset_ids"]["users"][1]) if path == "identity" else parent(c, path)
    )
    original = c["store"].snapshot(c["tenant"])[collection][rid]
    # Synthetic external replacement using two committed provider transactions.
    # No public create API is claimed to support choosing an old ID.
    external_edit(c, collection, rid, None)
    external_edit(c, collection, rid, original)
    with c["store"]._connect() as conn:
        assert (
            conn.execute(
                "SELECT generation FROM mockcorp_resource_versions WHERE tenant=%s "
                "AND collection=%s AND resource_id=%s",
                (c["tenant"], collection, rid),
            ).fetchone()[0]
            == 2
        )
        receipts = conn.execute(
            "SELECT count(*) FROM mockcorp_receipts WHERE tenant=%s", (c["tenant"],)
        ).fetchone()[0]
    before = c["store"].snapshot(c["tenant"])
    response = await c["client"].post(
        "/v1/assets/operations/preview",
        headers=auth("finance"),
        json={"actions": [foundation, restore]},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "asset_restore_parent_instance_changed", response.text
    assert c["store"].snapshot(c["tenant"]) == before
    with c["store"]._connect() as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM mockcorp_receipts WHERE tenant=%s", (c["tenant"],)
            ).fetchone()[0]
            == receipts
        )
        assert (
            conn.execute(
                "SELECT count(*) FROM mockcorp_asset_effects WHERE tenant=%s AND operation=%s",
                (c["tenant"], restore["operation"]),
            ).fetchone()[0]
            == 0
        )
