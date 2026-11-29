"""Opt-in real provider, two cases, six calls maximum; never part of deterministic collection."""

import asyncio
import os

import pytest
from apps.api.settings import Settings
from core.assistant.model import ConfiguredModel
from scripts.d3_smoke_evidence import artifact, save_artifact

from tests.test_d3_assistant_integration import input_turn, install, new, ok, run
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement, quote

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


class BudgetedModel(ConfiguredModel):
    async def complete(self, context):
        from scripts.model_smoke_budget import SmokeBudget

        budget = SmokeBudget(
            os.environ["CASEFLOW_D3_CALL_JOURNAL"],
            self.settings.assistant_budget_id,
            self.settings.assistant_budget_usd,
        )
        await asyncio.to_thread(budget.update, amount=self.reservation(context))
        return await super().complete(context)


@pytest.mark.parametrize("has_license", [False, True])
async def test_real_model_observation_loop(procurement, has_license):
    from apps.mockcorp.service import MockCorp

    assert os.environ.get("CASEFLOW_D3_SMOKE_APPROVED") == "yes", "explicit approval required"
    # Read endpoint/model/key only through the existing safe settings mechanism.
    real = Settings()
    assert ConfiguredModel(real).readiness() is None, "configuration or budget missing"
    assert 0 < real.assistant_budget_usd <= 0.12 and real.assistant_round_usd <= 0.06
    c = procurement
    settings = c["holder"][0]
    for field in (
        "planning_providers",
        "assistant_model_enabled",
        "assistant_budget_id",
        "assistant_budget_usd",
        "assistant_round_usd",
    ):
        setattr(settings, field, getattr(real, field))
    install(c, BudgetedModel(settings))
    if has_license:
        token = ok(await quote(c, "ci-seat", 2))["quote"]
        created = MockCorp(c["store"], c["store"].settings).execute(
            c["tenant"],
            "money.create_order",
            {"item": "ci-seat", "quantity": 2, "unit_price_cents": 5500, "quote": token},
            key="d3-real-smoke-fixture-license",
            actor="seed:isolated-test",
        )
        assert created.status == 201
        ok(
            await c["client"].put(
                "/v1/assets/metadata",
                headers=auth("security"),
                json={
                    "system": "money",
                    "resource_id": created.body["result"]["id"],
                    "department_id": "front",
                    "expected_version": 0,
                    "facts": {
                        "currency": "CNY",
                        "cost_department_id": "front",
                        "subscription_status": "active",
                        "renewal": "unknown",
                        "costs_complete": False,
                    },
                },
            )
        )
    before = c["store"].snapshot(c["tenant"])
    sid = await new(c, "procurement")
    body = await input_turn(
        c,
        sid,
        content=(
            "请先查询 ci-seat 商品，再查其可复用许可。若查到可用许可，建议优先复用；"
            "若查证没有可用许可，建议下一步取得报价，本轮不要实际询价。不要提交申请。"
        ),
    )
    result = await run(c, sid, body)
    async with c["service"].connection() as conn:
        count = (
            await (
                await conn.execute(
                    "SELECT count(*) AS n FROM approval_requests WHERE tenant=%s", (c["tenant"],)
                )
            ).fetchone()
        )["n"]
    save_artifact(
        artifact(
            "reuse" if has_license else "empty",
            result,
            before,
            c["store"].snapshot(c["tenant"]),
            count,
        )
    )
    assert result["mode"] == "model" and result["status"] == "completed"
    assert result["usage"]["known"] and 2 <= result["usage"]["tool_calls"] <= 6
    assert result["result"]["decision"]["candidate"]["action"] == (
        "reuse_license" if has_license else "request_quote"
    )
    assert c["store"].snapshot(c["tenant"]) == before
    assert count == 0
    assert result["result"]["decision"]["candidate"]["executable"] is False
    assert (
        result["result"]["decision"]["candidate"]["requires_explicit_proposal_confirmation"] is True
    )
