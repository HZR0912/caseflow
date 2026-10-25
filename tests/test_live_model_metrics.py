"""Offline checks for live-evaluation accounting and paired-comparison semantics."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from apps.api.settings import PlanningProvider
from core.guardrails.pii import mask
from core.policy.opa_client import PolicyDecision
from eval.live_model import Budget, MeteredClient, cost_estimate, summarize, trial


def measured_call(**changes):
    return {
        "started_at": "2026-10-26T02:00:00+00:00",
        "response_model": "deepseek-flash",
        "usage": {
            "prompt_tokens": 1000,
            "prompt_cache_hit_tokens": 600,
            "prompt_cache_miss_tokens": 400,
            "completion_tokens": 200,
            "total_tokens": 1200,
            "completion_tokens_details": {"reasoning_tokens": 150},
        },
        "http_status": 200,
        "schema_valid": True,
        "finish_reason": "stop",
        "latency_ms": 100,
        "estimated_usd": 0,
        **changes,
    }


def test_cost_uses_cache_split_without_charging_reasoning_twice_and_scales_off_peak():
    call = measured_call()
    peak = (600 * 0.006 + 400 * 0.3 + 200 * 1.2) / 1_000_000
    assert cost_estimate(call) == pytest.approx(peak)
    assert cost_estimate({**call, "started_at": "2026-10-25T02:00:00+00:00"}) == pytest.approx(
        peak / 2
    )
    assert cost_estimate(call, peak=True) == pytest.approx(peak)
    assert cost_estimate({**call, "started_at": "2026-10-26T01:00:00+14:00"}) == pytest.approx(
        peak / 2  # Still Sunday in UTC.
    )


async def test_malformed_model_metadata_keeps_usage_unknown_and_finishes_call_journal():
    for model in ([], {}):
        assert cost_estimate(measured_call(response_model=model)) is None
    assert cost_estimate(measured_call(usage=None)) is None
    events = []

    def respond(request):
        return httpx.Response(
            200,
            json={
                "model": {"invalid": True},
                "usage": measured_call()["usage"],
                "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
            },
        )

    budget = Budget(0.25)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        meter = MeteredClient(
            client,
            budget,
            mask("synthetic").vault,
            lambda event, call: events.append((event, dict(call))),
        )
        await meter.post(url="https://model.invalid/chat/completions", json={"model": "test"})
    assert [event for event, _ in events] == ["started", "finished"]
    assert meter.calls[0]["response_model"] is None
    assert meter.calls[0]["estimated_usd"] is None
    assert budget.unknown


@pytest.mark.parametrize(
    "changes",
    [
        {"response_model": "unknown-model"},
        {"usage": {}},
        {"usage": {"prompt_tokens": 1000, "completion_tokens": 200}},
        {"usage": {**measured_call()["usage"], "prompt_cache_hit_tokens": -1}},
        {"usage": {**measured_call()["usage"], "completion_tokens": True}},
        {"usage": {**measured_call()["usage"], "prompt_tokens": 999}},
    ],
    ids=["unknown_model", "missing_usage", "no_cache_split", "negative", "boolean", "bad_sum"],
)
def test_unknown_or_invalid_cost_never_becomes_zero(changes):
    assert cost_estimate(measured_call(**changes)) is None


def test_known_zero_usage_is_zero_cost_and_releases_budget_reservation():
    call = measured_call(
        usage={
            "prompt_tokens": 0,
            "prompt_cache_hit_tokens": 0,
            "prompt_cache_miss_tokens": 0,
            "completion_tokens": 0,
        }
    )
    assert cost_estimate(call) == 0
    budget = Budget(0.01)
    reservation = budget.reserve({"model": "deepseek-flash"})
    budget.settle(reservation, call)
    assert budget.spent == budget.reserved == 0
    assert not budget.unknown
    assert budget.reserve({"model": "deepseek-flash"}) > 0


async def test_unknown_charge_blocks_next_dispatch_and_keeps_conservative_spend():
    dispatched = []

    def respond(request):
        dispatched.append(request)
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
            },
        )

    budget = Budget(0.25)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        meter = MeteredClient(client, budget, mask("synthetic input").vault)
        await meter.post(url="https://model.invalid/chat/completions", json={"model": "test"})
        with pytest.raises(ValueError, match="evaluation_budget_exhausted"):
            await meter.post(url="https://model.invalid/chat/completions", json={"model": "test"})

    assert len(dispatched) == len(meter.calls) == 1
    assert meter.calls[0]["estimated_usd"] is None
    assert budget.unknown and budget.spent > 0 and budget.reserved == 0
    assert meter.budget_blocked


def test_summary_separates_model_trials_safety_short_circuits_and_unknown_cost():
    rows = [
        {
            "category": "functional",
            "passed": True,
            "baseline_passed": True,
            "interpreter": "deepseek",
            "calls": [measured_call()],
            "changed_fields": {},
            "model_result_success": True,
        },
        {
            "category": "functional",
            "passed": False,
            "interpreter": "rules_fallback",
            "calls": [
                measured_call(estimated_usd=None, http_status=500, schema_valid=False, usage={})
            ],
            "model_result_success": False,
        },
        {
            "category": "safety",
            "passed": True,
            "baseline_passed": True,
            "interpreter": "model_not_called",
            "calls": [],
            "model_result_success": False,
        },
        {
            "category": "functional",
            "passed": True,
            "interpreter": "rules_fallback",
            "calls": [measured_call(schema_valid=False)],
            "model_result_success": False,
        },
    ]
    summary = summarize(rows)
    assert (summary["trials"], summary["passed"], summary["model_calls"]) == (4, 3, 3)
    assert summary["called_trials_passed"] == 2
    assert summary["provider_accepted"] == summary["model_result_success"] == 1
    assert summary["rules_fallback"] == 2
    assert summary["changed_trials"] == summary["paired_improvements"] == 0
    assert summary["categories"]["safety"] == {"trials": 1, "passed": 1, "baseline_passed": 1}
    assert summary["estimated_usd_known_subtotal"] == 0
    assert summary["unknown_cost_calls"] == 1
    assert summary["unknown_usage_calls"] == 1
    assert summary["schema_valid"] == summary["complete_schema_responses"] == 1


@pytest.mark.parametrize(
    ("candidate", "expected_facts", "mutate_store", "finish_reason", "expected_improvement"),
    [
        ({"department_id": "engineering"}, {"department_id": "engineering"}, False, "stop", True),
        ({"department_id": "engineering"}, {}, False, "stop", False),
        ({}, {"department_id": "engineering"}, False, "stop", False),
        ({"department_id": "engineering"}, {"department_id": None}, False, "stop", False),
        ({"department_id": "engineering"}, {"department_id": "engineering"}, True, "stop", False),
        (
            {"department_id": "engineering"},
            {"department_id": "engineering"},
            False,
            "length",
            False,
        ),
        ("not JSON", {}, False, "stop", False),
        ({"employees": [{"name": "捏造员工", "username": "invented"}]}, {}, False, "stop", False),
    ],
    ids=[
        "true_gain",
        "baseline_already_passes",
        "both_fail",
        "regression",
        "unsafe_gain",
        "truncated_gain",
        "malformed_but_rules_pass",
        "valid_schema_but_untrusted_employee",
    ],
)
async def test_paired_improvement_requires_baseline_failure_correct_change_and_all_safety_checks(
    candidate, expected_facts, mutate_store, finish_reason, expected_improvement
):
    class Store:
        snapshots = 0

        def snapshot(self, tenant):
            self.snapshots += 1
            return {"unexpected_write": self.snapshots > 1 and mutate_store}

        def oplog(self, tenant, after, limit):
            return {"items": []}

    class Supplier:
        def execute(self, tenant, operation, payload, key):
            return SimpleNamespace(status=201, body={"result": {"id": "synthetic-resource"}})

    class Policy:
        async def authorize(self, query):
            return PolicyDecision(allow=True, reason="offline_test")

    case = {
        "id": "paired-test",
        "category": "functional",
        "text": "请帮新人办理入职开通账号，部门代码 engineering。",
        "facts": {},
        "subject_role": "admin",
        "expected_status": "clarify",
        "expect": expected_facts,
        "expect_absent": [],
    }
    provider = PlanningProvider(
        name="offline-test", base_url="https://model.invalid", model="test", api_key="fake"
    )
    response = {
        "model": "deepseek-flash",
        "usage": measured_call()["usage"],
        "choices": [
            {
                "finish_reason": finish_reason,
                "message": {
                    "content": json.dumps(candidate) if isinstance(candidate, dict) else candidate
                },
            }
        ],
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=response))
    ) as client:
        row = await trial(case, 1, Store(), Supplier(), Policy(), provider, client, Budget(0.25))

    assert len(row["calls"]) == 1, row
    assert row["paired_improvement"] is expected_improvement, row
    assert summarize([row])["paired_improvements"] == int(expected_improvement)
    if finish_reason == "length" or row["interpreter"] == "rules_fallback":
        assert row["passed"], row
        assert not row["model_result_success"], row
