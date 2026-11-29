"""Current handover values and revoked contacts on actual desktop/mobile pages."""

import pytest

from tests.p6_browser_acceptance import PersonnelApplication, prepare
from tests.test_access_lifecycle_integration import fixture
from tests.test_asset_inventory_integration import assets, closed, opa_server  # noqa: F401
from tests.test_p0_p1_http_closure import auth, set_inactive

pytestmark = pytest.mark.integration


async def test_real_handover_values_and_hr_revocation_pages(assets):  # noqa: F811
    c = assets
    await fixture(c)
    live = PersonnelApplication(c, "p8-final-handover")
    try:
        await live.start_api()
        live.start_worker()
        pid, eid = await prepare(live)
        preview = await live.page(
            "observe",
            "lead",
            expectedText="仓库负责人",
            handoverBasis="预演，尚未执行",
            contactsRevoked=False,
        )
        await live.browser("approve", "lead", eid)
        await live.until(eid, "awaiting_approval", "access", actor="finance")
        actual = await live.page(
            "observe",
            "lead",
            expectedText="原收据已确认",
            handoverBasis="原收据已确认",
            contactsRevoked=False,
            mobile=True,
        )
        before = c["store"].snapshot(c["tenant"])
        async with c["service"].connection() as conn:
            saved = await (
                await conn.execute(
                    "SELECT hr_confirmation FROM personnel_requests WHERE id=%s", (pid,)
                )
            ).fetchone()
        await set_inactive(c, "hr")
        live.stop(live.worker)
        live.stop(live.api)
        await live.start_api("api-restarted")
        live.start_worker("worker-restarted")
        revoked = await live.page(
            "observe",
            "lead",
            expectedText="原收据已确认",
            handoverBasis="原收据已确认",
            contactsRevoked=True,
            refresh=True,
            mobile=True,
        )
        denied = await live.client.get("/v1/personnel/requests/" + pid, headers=auth("hr"))
        assert denied.status_code == 403
        async with c["service"].connection() as conn:
            current = await (
                await conn.execute(
                    "SELECT hr_confirmation FROM personnel_requests WHERE id=%s", (pid,)
                )
            ).fetchone()
        assert current == saved
        assert c["store"].snapshot(c["tenant"]) == before
        live.report(
            dict(
                result="passed",
                personnel_id=pid,
                execution_id=eid,
                preview=preview,
                actual=actual,
                revoked=revoked,
                original_confirmation=saved,
            )
        )
    finally:
        await live.close()
