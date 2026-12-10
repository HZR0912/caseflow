"""Unlimited-budget switch against real PG/OPA; the provider is an HTTP transport double."""

import json
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from apps.api.assistant import followup_model
from core.assistant.followup_model import FollowupModel

from tests.test_d2_assistant_integration import BASE, new, ok
from tests.test_d3_assistant_integration import (
    input_turn,
    install,
    model_response,
    paid_model,
    run,
)
from tests.test_d8_followup_integration import path, read, submitted
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration

CONTEXT = {
    "business": "offboarding",
    "user": {"content": "请查证可办理的信息", "facts": {}, "provenance": {}},
    "observations": [],
    "limits": {"remaining_tools": 6},
}


def unlimited(c, handler, **overrides):
    values = dict(assistant_budget_unlimited=True, assistant_budget_id="", assistant_budget_usd=0)
    return paid_model(c, handler, **{**values, **overrides})


async def test_conversation_list_reports_whether_the_model_can_be_used(closed):
    c = closed
    # Default isolated settings: the assistant model is not enabled.
    listed = ok(await c["client"].get(BASE, headers=auth("emp")))
    assert listed["assistant_model"] == {"available": False, "reason": "model_not_enabled"}
    model = unlimited(c, lambda request: model_response(request))
    install(c, model)
    try:
        listed = ok(await c["client"].get(BASE, headers=auth("emp")))
        assert listed["assistant_model"] == {"available": True, "reason": None}
        # Availability only: no provider, model name, endpoint or key leaves the server.
        assert set(listed) == {"items", "next_cursor", "assistant_model", "supports_thinking_mode"}
        assert listed["supports_thinking_mode"] is False
    finally:
        await model.client.aclose()


async def ledger(c):
    async with c["service"].connection() as conn:
        return await (
            await conn.execute("SELECT budget_id,reserved_usd FROM assistant_model_budgets")
        ).fetchall()


async def test_unlimited_runs_are_not_stopped_by_a_cumulative_ceiling(closed):
    c = closed
    calls = []

    def handler(request):
        calls.append(request)
        return model_response(request)

    model = unlimited(c, handler)
    install(c, model)
    try:
        before = await ledger(c)
        results = []
        for _ in range(3):
            sid = await new(c)
            results.append(await run(c, sid, await input_turn(c, sid)))
        assert [r["status"] for r in results] == ["completed"] * 3, results
        assert len(calls) == 3
        # Each run still records its own reservation and reported usage.
        assert all(Decimal(r["usage"]["reserved_usd"]) > 0 for r in results)
        assert all(r["usage"]["known"] for r in results)
        # No cumulative ledger row is created or advanced without a configured budget.
        assert await ledger(c) == before
    finally:
        await model.client.aclose()


async def test_configured_budget_still_caps_when_the_switch_is_on(closed):
    c = closed
    calls = []

    def handler(request):
        calls.append(request)
        return model_response(request)

    model = unlimited(c, handler, assistant_budget_id="capped-" + str(uuid4()))
    model.settings.assistant_budget_usd = float(model.reservation(CONTEXT) * Decimal("1.5"))
    install(c, model)
    try:
        sid = await new(c)
        assert (await run(c, sid, await input_turn(c, sid)))["status"] == "completed"
        sid = await new(c)
        second = await run(c, sid, await input_turn(c, sid))
        assert second["result"]["reason"] == "assistant_total_budget_exhausted", second
        assert len(calls) == 1
    finally:
        await model.client.aclose()


async def test_per_run_ceiling_is_kept_under_the_switch(closed):
    c = closed
    calls = []

    def handler(request):
        calls.append(request)
        return model_response(request)

    model = unlimited(c, handler, assistant_round_usd=0.000001)
    install(c, model)
    try:
        sid = await new(c)
        result = await run(c, sid, await input_turn(c, sid))
        assert result["result"]["reason"] == "assistant_model_budget_exhausted"
        assert result["usage"]["model_calls"] == 0 and not calls
    finally:
        await model.client.aclose()


async def test_followup_explanation_is_not_stopped_by_a_cumulative_ceiling(procurement):
    c = procurement
    sid, row = await submitted(c)
    calls = []

    def handler(request):
        calls.append(request)
        context = json.loads(json.loads(request.content)["messages"][1]["content"])
        facts = context["facts"]
        counts = context["verified_counts"]
        content = dict(
            schema_version=1,
            state=facts["progress"]["state"],
            fact_version=context["fact_version"],
            message="按当前事实进入原办理流程核对。",
            next_action=facts["allowed_actions"][-1]["id"],
            delivered_seats=counts["delivered_seats"],
            remaining_seats=counts["remaining_seats"],
            evidence=["progress"],
        )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(content)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 40},
            },
        )

    base = unlimited(c, handler)
    model = FollowupModel(base.settings, base.client)
    c["api"].dependency_overrides[followup_model] = lambda: model
    try:
        before = await ledger(c)
        feed = ok(await read(c, sid, row["id"]))
        results = []
        for _ in range(2):
            results.append(
                ok(
                    await c["client"].post(
                        path(sid, row["id"]) + "/explanations",
                        headers={**auth("emp"), "Idempotency-Key": str(uuid4())},
                        json={"fact_version": feed["fact_version"]},
                    )
                )
            )
        assert [r["mode"] for r in results] == ["model", "model"], results
        assert len(calls) == 2
        assert all(Decimal(r["usage"]["reserved_usd"]) > 0 for r in results)
        assert await ledger(c) == before
        assert BASE  # shared route prefix; keeps the import explicit for readers
    finally:
        await base.client.aclose()
