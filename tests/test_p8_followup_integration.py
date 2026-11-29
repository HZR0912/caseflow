"""Unfinished checklist contacts must follow current authority, not old signers."""

import pytest

from tests.test_asset_inventory_integration import assets, closed, opa_server  # noqa: F401
from tests.test_p0_p1_http_closure import auth, set_inactive
from tests.test_p6_personnel_integration import confirm, detail, fixture, handover, intake

pytestmark = pytest.mark.integration


async def test_unfinished_checklist_does_not_assign_revoked_hr(assets):  # noqa: F811
    c = assets
    await fixture(c)
    row = await handover(c, await confirm(c, await intake(c)))
    pending = [i for i in row["checklist"] if i["destination"] == "pending_disposal"]
    assert pending and all(i["responsible_person"] == "hr" for i in pending)
    before = c["store"].snapshot(c["tenant"])
    async with c["service"].connection() as conn:
        original = await (
            await conn.execute(
                "SELECT hr_confirmation,preparation FROM personnel_requests WHERE id=%s",
                (row["id"],),
            )
        ).fetchone()
    await set_inactive(c, "hr")
    current = await detail(c, row)
    assert current["followup"]["status"] == "pending_assignment"
    assert not current["followup"]["candidate_ids"]
    pending = [i for i in current["checklist"] if i["destination"] == "pending_disposal"]
    assert pending and all(i["responsible_person"] is None for i in pending)
    denied = await c["client"].get("/v1/personnel/requests/" + row["id"], headers=auth("hr"))
    assert denied.status_code == 403
    async with c["service"].connection() as conn:
        saved = await (
            await conn.execute(
                "SELECT hr_confirmation,preparation FROM personnel_requests WHERE id=%s",
                (row["id"],),
            )
        ).fetchone()
    assert saved == original
    assert c["store"].snapshot(c["tenant"]) == before
