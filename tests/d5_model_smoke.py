"""Opt-in real model: HR observation branches; no confirmation or business writes."""

import json
import os
from pathlib import Path

import pytest
from apps.api.settings import Settings
from scripts.d5_budget import BUDGET_ID, BUDGET_USD, ROUND_USD, BudgetedModel, budget

from tests.test_d3_assistant_integration import input_turn, install, new, run
from tests.test_p0_p1_http_closure import closed, opa_server
from tests.test_p5_onboarding_integration import prepare_person, prepare_template
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


def save_evidence(has_hr, body):
    target = Path(os.environ["CASEFLOW_D5_EVIDENCE"])
    target.mkdir(parents=True, exist_ok=True)
    with (target / f"api-hr-{has_hr}.json").open("x", encoding="utf-8") as handle:
        json.dump(body, handle, ensure_ascii=False, indent=2)


@pytest.mark.parametrize("has_hr", [False, True])
async def test_real_onboarding_hr_observation_branch(procurement, has_hr):
    assert os.environ.get("CASEFLOW_D5_SMOKE_APPROVED") == "yes"
    real = Settings()
    c = procurement
    settings = c["holder"][0]
    settings.planning_providers = real.planning_providers
    settings.assistant_model_enabled = True
    settings.assistant_budget_id = BUDGET_ID
    settings.assistant_budget_usd = float(BUDGET_USD)
    settings.assistant_round_usd = ROUND_USD
    model = BudgetedModel(settings)
    assert model.readiness() is None
    install(c, model)
    if has_hr:
        await prepare_template(c)
        await prepare_person(c, "emp", username="d5_real_model_emp")
    before = c["store"].snapshot(c["tenant"])
    sid = await new(c, "onboarding")
    turn = await input_turn(
        c,
        sid,
        content=(
            "请为我办理入职账号、邮箱和岗位资源。先查询当前范围 HR 记录；"
            "如有记录，继续查询该人员岗位模板并依据观察提出方案；"
            "没有 HR 记录则明确等待确认。不要提交或执行。"
        ),
    )
    result = await run(c, sid, turn)
    save_evidence(
        has_hr,
        dict(
            case_id=f"api-hr-{has_hr}",
            batch=os.environ["CASEFLOW_D5_BATCH"],
            run=result,
            before=before,
            after=c["store"].snapshot(c["tenant"]),
            budget=budget().update(),
        ),
    )
    print(
        {
            "has_hr": has_hr,
            "mode": result["mode"],
            "model": result["model"],
            "status": result["status"],
            "usage": result["usage"],
            "reason": (result["result"] or {}).get("reason"),
            "diagnostic": (result["result"] or {}).get("diagnostic"),
        }
    )
    assert result["mode"] == "model" and result["status"] == "completed"
    assert result["usage"]["known"] and 1 <= result["usage"]["model_calls"] <= 3
    assert all(r["protocol"] == "validated" for r in result["result"]["model_responses"])
    decision = result["result"]["decision"]
    tools = [o["tool"] for o in result["result"]["observations"]]
    assert "people" in tools
    if has_hr:
        assert "templates" in tools
        assert decision["candidate"]["action"] == "prepare_onboarding"
    else:
        assert not decision["candidate"] and decision["questions"]
    assert c["store"].snapshot(c["tenant"]) == before
