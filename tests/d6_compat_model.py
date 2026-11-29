"""Shared D3/D4/D5 real-model compatibility; every call uses the D6 fee ledger."""

import os
from pathlib import Path

import pytest
from scripts import d6_budget

from tests import d4_model_smoke, d5_model_smoke
from tests.test_p0_p1_http_closure import closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


def fence(module, monkeypatch):
    assert os.environ.get("CASEFLOW_D6_SMOKE_APPROVED") == "yes"
    d6_budget.budget().update(claim=True)
    for name in ("BUDGET_ID", "BUDGET_USD", "ROUND_USD", "BudgetedModel"):
        monkeypatch.setattr(module, name, getattr(d6_budget, name))


@pytest.mark.parametrize("has_license", [False, True], ids=["empty", "reuse"])
async def test_shared_d3_d4_real_model_compatibility(procurement, monkeypatch, has_license):
    fence(d4_model_smoke, monkeypatch)
    monkeypatch.setenv("CASEFLOW_D4_SMOKE_APPROVED", "yes")
    monkeypatch.setenv(
        "CASEFLOW_D4_EVIDENCE_DIR", str(Path(os.environ["CASEFLOW_D6_EVIDENCE"]) / "d3-d4")
    )
    await d4_model_smoke.test_real_procurement_model(
        procurement, has_license, 1, d4_model_smoke.GOALS[0][1]
    )


@pytest.mark.parametrize("has_hr", [False, True], ids=["no_hr", "hr"])
async def test_shared_d5_real_model_compatibility(procurement, monkeypatch, has_hr):
    fence(d5_model_smoke, monkeypatch)
    monkeypatch.setattr(d5_model_smoke, "budget", d6_budget.budget)
    monkeypatch.setenv("CASEFLOW_D5_SMOKE_APPROVED", "yes")
    monkeypatch.setenv("CASEFLOW_D5_BATCH", os.environ["CASEFLOW_D6_BATCH"])
    monkeypatch.setenv("CASEFLOW_D5_EVIDENCE", str(Path(os.environ["CASEFLOW_D6_EVIDENCE"]) / "d5"))
    await d5_model_smoke.test_real_onboarding_hr_observation_branch(procurement, has_hr)
