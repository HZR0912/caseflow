"""Offline negative controls: every permitted transport here is synthetic."""

import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from core.assistant import model_trace
from core.assistant.model import ConfiguredModel
from core.errors import ApprovalError
from pydantic import SecretStr
from scripts import procurement_v2_live_budget as budget
from scripts.rollback_live_llm_guard import (
    APPROVAL_ENV,
    HTTP_FIELDS,
    LiveGuard,
    _validated_provider,
    guard_from_environment,
    read_trace,
    runtime_environment,
    verify_step_evidence,
)

HOST = "test-provider.invalid"
MODEL = "fixture-model"
SECRET = "synthetic-only-secret-A892c"
RAW = json.dumps(
    [
        {
            "base_url": "https://" + HOST + "/v1",
            "api_key": SECRET,
            "model": MODEL,
            "input_usd_per_million": 0,
            "output_usd_per_million": 0,
        }
    ]
)


@pytest.fixture
def guard(tmp_path, monkeypatch):
    path = tmp_path / "live_llm_budget.json"
    monkeypatch.setattr(budget, "ROLLBACK_LIVE_PATH", path)
    instance = LiveGuard(
        _validated_provider(RAW, HOST, hard_cap=True), tmp_path / "wire.jsonl", role="api"
    )
    return path, instance


def test_verify_copy_uses_canonical_ledger(tmp_path):
    root = tmp_path / "checkout"
    verify_copy = root / "tmp/sol_swarm_plan/verify_copy"
    assert budget._rollback_live_path(verify_copy) == budget._rollback_live_path(root)


def test_paid_guard_will_not_start_without_seeded_ledger(guard, monkeypatch):
    monkeypatch.setenv(APPROVAL_ENV, "yes")
    with pytest.raises(ApprovalError, match="live_budget_ledger_required"):
        guard_from_environment()
    assert not guard[0].exists()


def snapshot(path):
    return budget.read_live_budget(path)


def spec(trace, expected="MODEL_REQUIRED"):
    return dict(
        expected_path=expected,
        parent_trace=trace,
        touchpoint="procurement_turn",
        endpoint_host=HOST,
        requested_model=MODEL,
        schema="TurnProposal",
    )


@pytest.mark.parametrize(
    "reason",
    ["invalid_turn_proposal", "condition_not_verified", "investigation_not_validated"],
)
def test_investigation_decision_exports_only_static_labels(guard, reason):
    path, g = guard
    parent = uuid4().hex
    event = dict(
        parent_trace=parent,
        touchpoint="procurement_investigation",
        decision_source="fallback",
        schema="turn_proposal.v2",
        selected_branch="emit_proposal",
        fallback_reason=reason,
    )
    g.decision(event)
    g.decision({**event, "fallback_reason": SECRET, "selected_branch": "not_an_allowed_label"})
    accepted, redacted = read_trace(g.file)
    assert (accepted["fallback_reason"], accepted["selected_branch"]) == (reason, "emit_proposal")
    assert redacted["fallback_reason"] is redacted["selected_branch"] is None
    assert SECRET not in g.file.read_text(encoding="utf-8")
    state = snapshot(path)
    with pytest.raises(AssertionError, match="invalid_or_unused_business_decision"):
        verify_step_evidence(spec(parent), [accepted], state, state)


def response(*, finish="stop", content='{"ok":true}', usage=True, status=200):
    return httpx.Response(
        status,
        json={
            "model": MODEL,
            "choices": [{"finish_reason": finish, "message": {"content": content}}],
            "usage": {"prompt_tokens": 23, "completion_tokens": 8} if usage else {},
            "extra": SECRET,
        },
        headers={"ignored": SECRET},
    )


def settings():
    provider = SimpleNamespace(
        name="local-fixture",
        model=MODEL,
        base_url=f"https://{HOST}/v1",
        api_key=SecretStr(SECRET),
        timeout_s=2,
    )
    return SimpleNamespace(planning_providers=[provider])


async def perform(guard, handler, parent, *, source="model", direct=False, wire_options=None):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        with guard.install(offline=True), model_trace.observe(guard.callback, parent_trace=parent):
            with model_trace.outbound("procurement_turn") as scope:
                if direct:
                    await client.post(
                        f"https://{HOST}/v1/chat/completions",
                        headers={
                            "Authorization": "Bearer " + SECRET,
                            "x-ignored": SECRET,
                        },
                        json={"model": MODEL, "max_tokens": 100, "messages": [SECRET]}
                        | (
                            {"response_format": {"type": "json_object"}}
                            if wire_options is None
                            else wire_options
                        ),
                    )
                else:
                    await ConfiguredModel(settings(), client).complete({"ignored": SECRET})
            scope.decision(
                source,
                schema="TurnProposal",
                protocol="validated",
                selected_branch="ready",
                fallback_reason=(SECRET if source != "model" else None),
            )


@pytest.mark.parametrize(
    "content", ["Enough evidence to finish searching.", None], ids=["text", "null"]
)
@pytest.mark.parametrize(
    ("wire_options", "valid"),
    [
        ({"tools": [{"type": "function", "function": {"name": "read_catalog"}}]}, True),
        ({"response_format": {"type": "json_object"}}, False),
        ({"response_format": {"type": "json_schema"}}, False),
    ],
)
async def test_stop_content_validation_follows_outbound_format(guard, content, wire_options, valid):
    path, g = guard
    await perform(
        g,
        lambda _: response(content=content),
        uuid4().hex,
        direct=True,
        wire_options=wire_options,
    )
    send, _ = read_trace(g.file)
    assert send["status"] == 200
    assert send["response_model"] == (MODEL if valid else None)
    assert send["finish_reason"] == ("stop" if valid else None)
    assert send["usage_known"] is valid
    assert send["input_tokens"] == (23 if valid else None)
    assert send["output_tokens"] == (8 if valid else None)
    assert snapshot(path)["calls"] == 1


async def test_positive_and_replay(guard):
    path, g = guard
    parent = uuid4().hex
    before = snapshot(path)
    await perform(g, lambda _: response(), parent)
    after, rows = snapshot(path), read_trace(g.file)
    result = verify_step_evidence(spec(parent), rows, before, after)
    assert result == {"model_calls": 1, "adopted_call_id": rows[0]["call_id"]}
    assert verify_step_evidence(spec(parent, "REPLAY"), [], after, after)["model_calls"] == 0
    assert verify_step_evidence(spec(parent, "RULE_REQUIRED"), [], after, after)["model_calls"] == 0
    with pytest.raises(AssertionError):
        verify_step_evidence(spec(parent), [], after, after)
    with pytest.raises(AssertionError):
        verify_step_evidence(spec(uuid4().hex), rows, before, after)
    assert set(rows[0]) == set(HTTP_FIELDS)
    assert SECRET not in g.file.read_text(encoding="utf-8")
    assert SECRET not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "case",
    [
        "provider_down",
        "timeout",
        "missing_finish",
        "length",
        "bad_wire_json",
        "bad_content_json",
        "missing_usage",
        "discarded",
        "fallback",
        "missing_adoption",
        "tester_impostor",
    ],
)
async def test_negative_controls(case, guard):
    path, g = guard
    parent = uuid4().hex
    before = snapshot(path)

    def handler(request):
        if case == "provider_down":
            return response(status=503)
        if case == "timeout":
            raise httpx.ReadTimeout(SECRET, request=request)
        if case == "bad_wire_json":
            return httpx.Response(200, content=b"not-json")
        return response(
            finish={"missing_finish": None, "length": "length"}.get(case, "stop"),
            content=SECRET if case == "bad_content_json" else '{"ok":true}',
            usage=case != "missing_usage",
        )

    g.role = "tester" if case == "tester_impostor" else "api"
    if case == "timeout":
        with pytest.raises(httpx.ReadTimeout):
            await perform(g, handler, parent, direct=True)
    else:
        await perform(
            g,
            handler,
            parent,
            direct=True,
            source=case if case in {"discarded", "fallback"} else "model",
        )
    rows = read_trace(g.file)
    if case == "missing_adoption":
        rows = rows[:1]
    after = snapshot(path)
    assert after["calls"] == 1 and Decimal(after["reserved_usd"]) == budget.MIN_USD
    with pytest.raises(AssertionError):
        verify_step_evidence(spec(parent), rows, before, after)
    assert SECRET not in g.file.read_text(encoding="utf-8")


@pytest.mark.parametrize("limit", ["calls", "usd"])
async def test_no_send_at_limits(limit, guard):
    path, g = guard
    count = budget.ROLLBACK_LIVE_MAX_CALLS if limit == "calls" else 1
    each = budget.MIN_USD if limit == "calls" else budget.ROLLBACK_LIVE_CAP_USD
    saved = snapshot(path)
    saved.update(
        calls=count,
        reserved_usd=str(each * count),
        reservations=[{"call": i, "usd": str(each)} for i in range(1, count + 1)],
    )
    path.write_text(json.dumps(saved), encoding="utf-8")
    parent = uuid4().hex
    with pytest.raises(ApprovalError, match="live_budget_exhausted"):
        await perform(g, lambda _: pytest.fail("transport invoked"), parent, direct=True)
    rows = read_trace(g.file)
    assert len(rows) == 1 and rows[0]["status"] == "blocked" and rows[0]["reservation_seq"] is None
    assert snapshot(path) == saved
    with pytest.raises(AssertionError):
        verify_step_evidence(spec(parent), rows, saved, saved)


def test_legacy_upgrade_and_contention(guard):
    path, _ = guard
    history = [{"call": i, "usd": "0.008"} for i in (1, 2)]
    legacy = snapshot(path)
    legacy.update(max_calls=None, calls=2, reserved_usd="0.016", reservations=history)
    path.write_text(json.dumps(legacy), encoding="utf-8")
    assert snapshot(path)["max_calls"] == 2000
    assert json.loads(path.read_text(encoding="utf-8")) == legacy

    def reserve(_):
        return budget.reserve_live_call(path, 0, label=uuid4().hex)["calls"]

    with ThreadPoolExecutor(max_workers=5) as pool:
        assert sorted(pool.map(reserve, range(10))) == list(range(3, 13))
    saved = snapshot(path)
    assert saved["reservations"][:2] == history
    assert saved["max_calls"] == 2000 and saved["reserved_usd"] == "0.096"


def test_minimum_env_and_price_fail_closed():
    minimal = runtime_environment(
        {
            "Path": "runtime",
            "PLANNING_PROVIDERS": RAW,
            "api_key": SECRET,
            "GITHUB_TOKEN": SECRET,
            "ENV": "prod",
        }
    )
    assert minimal["PATH"] == "runtime"
    assert not {"PLANNING_PROVIDERS", "API_KEY", "GITHUB_TOKEN", "ENV"} & minimal.keys()
    assert SECRET not in json.dumps(minimal)
    for host, price in ((HOST, False), (HOST, True), ("wrong.invalid", True)):
        with pytest.raises(ApprovalError, match="not_authorized"):
            _validated_provider(RAW, host, price_attested=price)


async def test_real_mode_rejects_mock_and_disables_egress(guard):
    path, g = guard
    with g.install():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: pytest.fail("mock allowed in live run"))
        ) as client:
            with pytest.raises(ApprovalError, match="transport_not_authorized"):
                await ConfiguredModel(settings(), client).complete({})
    assert snapshot(path)["calls"] == 0
    assert read_trace(g.file)[0]["status"] == "blocked"
