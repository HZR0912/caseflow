"""D1 additive capabilities against the original PG/OPA business routes."""

import pytest

from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "actor,duty",
    [
        ("emp", "employee"),
        ("lead", "manager"),
        ("hr", "hr"),
        ("finance", "finance"),
        ("security", "security"),
    ],
)
async def test_business_capabilities_match_directory_and_personnel_permission(closed, actor, duty):  # noqa: F811
    c = closed
    response = await c["client"].get("/v1/workspace/capabilities", headers=auth(actor))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["schema_version"] == 2
    assert body["views"]["duty"] == duty
    assert body["views"]["assistant"] and body["views"]["workspace"]
    assert body["recommended_view"] == ("assistant" if actor == "emp" else "workspace")
    directory = await c["client"].get("/v1/onboarding/personnel", headers=auth(actor))
    assert body["businesses"]["onboarding"]["can_read_candidates"] == (directory.status_code == 200)
    if actor == "finance":
        assert directory.status_code == 403
        assert directory.json()["detail"] == "onboarding_lead_relationship_required"
        assert not body["businesses"]["onboarding"]["can_start"]
        assert body["businesses"]["procurement"]["can_start"]
    for kind in ("offboarding", "role_change"):
        assert body["businesses"][kind]["can_start"]
        assert not body["businesses"][kind]["can_read_candidates"]


async def test_old_fields_and_denied_onboarding_do_not_poison_other_capabilities(closed):  # noqa: F811
    c = closed
    finance = (await c["client"].get("/v1/workspace/capabilities", headers=auth("finance"))).json()
    assert finance["can_read_personnel"] and finance["can_request_procurement"]
    assert not finance["businesses"]["onboarding"]["can_read_candidates"]
    assert finance["businesses"]["offboarding"]["can_start"]
    assert not finance["can_read_ledger"]  # Original fixture deliberately has no ledger capability.
    denied = await c["client"].get("/v1/workspace/capabilities")
    assert denied.status_code == 401
