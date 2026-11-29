"""D9 natural goals reuse original business assertions without replacing model candidates."""

import os

import pytest
from scripts.d9_budget import BUDGET_ID, BUDGET_USD, ROUND_USD, budget

from tests import d4_model_browser as p4
from tests import d5_model_browser as p5
from tests import d6_model_browser as p6
from tests.d4_browser_acceptance import D4Application
from tests.d9_model_eval import CASES
from tests.p6_browser_acceptance import PersonnelApplication
from tests.p7_browser_acceptance import ProcurementApplication
from tests.test_asset_inventory_integration import assets
from tests.test_p0_p1_http_closure import closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["assets", "closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


def case(cid):
    return next(c for c in CASES if c["case_id"] == cid)


def configure(module, monkeypatch, cid, base):
    assert os.environ.get("CASEFLOW_D9_SMOKE_APPROVED") == "yes"
    budget().update(claim=True)
    os.environ["CASEFLOW_D9_CASE"] = cid
    for key, value in dict(
        BUDGET_ID=BUDGET_ID, BUDGET_USD=BUDGET_USD, ROUND_USD=ROUND_USD, budget=budget
    ).items():
        monkeypatch.setattr(module, key, value, raising=False)

    def spawn(self, label, code):
        if label.startswith("api"):
            code = (
                "import runpy; runpy.run_module('tests.d9_model_api_process',run_name='__main__')"
            )
        if module is p6 and label.startswith("worker"):
            code = "import os; os.environ['MOCKCORP_TRANSPORT']='mcp_stdio'; " + code
        return base.spawn(self, label, code)

    monkeypatch.setattr(module.ModelApplication, "spawn", spawn)


async def test_natural_procurement_page(procurement, monkeypatch):
    configure(p4, monkeypatch, "P01", D4Application)
    monkeypatch.setenv("CASEFLOW_D4_SMOKE_APPROVED", "yes")
    monkeypatch.setenv("CASEFLOW_D4_BATCH", os.environ["CASEFLOW_D9_BATCH"])
    monkeypatch.setenv("CASEFLOW_D4_EVIDENCE_DIR", os.environ["CASEFLOW_D9_EVIDENCE"])
    monkeypatch.setattr(p4, "goal_instruction", lambda goal: goal)
    await p4.test_model_driven_procurement_browser(
        procurement,
        False,
        1,
        case("P01")["goal"],
        allowed_new_actions={"request_quote", "prepare_procurement"},
    )


@pytest.mark.parametrize("purchase", [False, True], ids=["O01", "O02"])
async def test_natural_onboarding_page(procurement, monkeypatch, purchase):
    cid = "O02" if purchase else "O01"
    configure(p5, monkeypatch, cid, ProcurementApplication)
    monkeypatch.setenv("CASEFLOW_D5_SMOKE_APPROVED", "yes")
    monkeypatch.setenv("CASEFLOW_D5_BATCH", os.environ["CASEFLOW_D9_BATCH"])
    original = p5.page

    async def natural_page(live, action, **kwargs):
        if action == "model_suggest":
            kwargs["goal"] = case(cid)["goal"]
        return await original(live, action, **kwargs)

    monkeypatch.setattr(p5, "page", natural_page)
    await p5.test_model_driven_onboarding_browser(procurement, purchase)


@pytest.mark.parametrize(
    "operation,cid", [("offboarding", "F01"), ("role_change", "R01"), ("temporary_access", "R02")]
)
async def test_natural_personnel_page(closed, monkeypatch, operation, cid):
    configure(p6, monkeypatch, cid, PersonnelApplication)
    monkeypatch.setenv("CASEFLOW_D6_SMOKE_APPROVED", "yes")
    monkeypatch.setattr(p6, "goal", lambda op: case(cid)["goal"])
    await p6.test_real_model_personnel_browser(closed, operation)
