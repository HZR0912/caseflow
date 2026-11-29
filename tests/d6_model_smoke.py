"""Opt-in paid D6 ASGI API samples; external model, PG/OPA and MockCorp MCP reads."""

import json
import os
from pathlib import Path
from uuid import uuid4

import pytest
from apps.api.settings import Settings
from scripts.d6_budget import BUDGET_ID, BUDGET_USD, ROUND_USD, BudgetedModel, budget

from tests.test_asset_inventory_integration import assets, closed, opa_server
from tests.test_d2_assistant_integration import new, ok, post
from tests.test_d3_assistant_integration import install
from tests.test_d6_personnel_integration import goal, setup
from tests.test_p0_p1_http_closure import auth

__all__ = ["assets", "closed", "opa_server"]
pytestmark = pytest.mark.integration


def configure(c):
    assert os.environ.get("CASEFLOW_D6_SMOKE_APPROVED") == "yes"
    budget().update(claim=True)
    settings = c["holder"][0]
    settings.planning_providers = Settings().planning_providers
    settings.assistant_model_enabled = True
    settings.assistant_budget_id = BUDGET_ID
    settings.assistant_budget_usd = float(BUDGET_USD)
    settings.assistant_round_usd = ROUND_USD
    model = BudgetedModel(settings)
    assert model.readiness() is None
    install(c, model)


def save(case, body):
    target = Path(os.environ["CASEFLOW_D6_EVIDENCE"])
    target.mkdir(parents=True, exist_ok=True)
    with (target / (case + ".json")).open("x", encoding="utf-8") as handle:
        json.dump(body, handle, ensure_ascii=False, indent=2)


async def sample(c, operation, *, blocked=False):
    await setup(c, operation)
    configure(c)
    if blocked:
        await protect(c)
    before = c["store"].snapshot(c["tenant"])
    sid = await new(c, "offboarding" if operation == "offboarding" else "role_change", who="hr")
    turn = dict(turn_key=str(uuid4()), expected_version=0, content=goal(operation))
    ok(await post(c, f"/{sid}/turns", turn, "hr"))
    result = ok(
        await post(c, f"/{sid}/runs", dict(turn_key=turn["turn_key"], expected_version=1), "hr")
    )
    case = operation + ("-blocked" if blocked else "-complete")
    save(
        case,
        dict(
            case=case,
            batch=os.environ["CASEFLOW_D6_BATCH"],
            protocol="ASGI API; real model HTTPS; PG; OPA; MockCorp ASGI inventory",
            run=result,
            before=before,
            after=c["store"].snapshot(c["tenant"]),
            budget=budget().update(),
        ),
    )
    assert result["mode"] == "model" and result["status"] == "completed", result
    assert result["usage"]["known"] and result["usage"]["model_calls"] <= 3
    assert result["usage"]["tool_calls"] >= 2
    assert all(r["protocol"] == "validated" for r in result["result"]["model_responses"])
    decision = result["result"]["decision"]
    assert {o["tool"] for o in result["result"]["observations"]} >= {"people", "personnel_context"}
    if blocked:
        assert not decision["candidate"] and decision["blockers"] and decision["questions"]
    else:
        assert decision["personnel_draft"]["operation"] == operation
        assert decision["candidate"]["evidence"] == decision["personnel_draft"]["evidence"]
    assert c["store"].snapshot(c["tenant"]) == before


async def protect(c):
    uid = c["asset_ids"]["users"][1]
    async with c["service"].connection() as conn:
        account = await (
            await conn.execute(
                "SELECT * FROM mockcorp_accounts WHERE tenant=%s "
                "AND system='identity' AND external_id=%s",
                (c["tenant"], uid),
            )
        ).fetchone()
    body = {
        k: account["data"][k]
        for k in (
            "system",
            "external_id",
            "department_id",
            "identity_user_id",
            "kind",
            "receive_eligible",
            "sessions_complete",
            "sessions",
        )
    }
    response = await c["client"].put(
        "/v1/assets/accounts",
        headers=auth("security"),
        json=dict(
            **body,
            protected=True,
            protection_reasons=["d6_test_protected"],
            expected_version=account["version"],
        ),
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("blocked", [False, True], ids=["complete", "protected"])
async def test_real_offboarding_samples(assets, blocked):
    await sample(assets, "offboarding", blocked=blocked)


@pytest.mark.parametrize("operation", ["role_change", "temporary_access"])
async def test_real_role_and_temporary_samples(closed, operation):
    await sample(closed, operation)
