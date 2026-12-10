"""Zero-cost regression tests for the external acceptance simulator and scoring."""

import asyncio
import json
import subprocess
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from apps.api.settings import PlanningProvider
from core.errors import ApprovalError
from pydantic import ValidationError
from scripts import procurement_conversation_acceptance_tester as tester_module
from scripts.procurement_conversation_acceptance import (
    FORMAL_IDS,
    ROOT,
    operating_env,
    planned_ids,
    resolve_formal,
)
from scripts.procurement_conversation_acceptance_evidence import digest, write
from scripts.procurement_conversation_acceptance_tester import (
    InfrastructureError,
    SimTurn,
    SimulatorError,
    batch_assessment,
    classify_failure,
    draft_slots,
    next_message,
    probe_dev_wire,
    retry_invalid_trial,
    score_draft,
    trial_status,
)
from scripts.procurement_formal_budget import journal
from scripts.procurement_v2_live_budget import MAX_USD, read_live_budget, reserve_live_call

from tests.procurement_conversation_acceptance import (
    BATCH_ASSESSMENT_SCHEMA,
    CASE_ASSESSMENT_SCHEMA,
    Runner,
    browser_api_calls,
    enforce_case_verdict,
    finalize_batch,
)
from tests.test_procurement_formal_v5 import price_report

BASE = "https://simulator.example.invalid/v1"


@pytest.fixture
def provider():
    return PlanningProvider(
        name="offline",
        base_url=BASE,
        model="gpt-6.2-sol",
        api_key="offline-only",
        input_usd_per_million=0,
        output_usd_per_million=0,
    )


@pytest.fixture
def budget(tmp_path, monkeypatch):
    path = tmp_path / "budget.json"
    journal(path).update(claim=True)
    monkeypatch.setenv("CASEFLOW_FORMAL_BUDGET", str(path))
    return path


def completion(content):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def payloads(route):
    return [json.loads(call.request.content) for call in route.calls]


def check_budget(budget, n):
    saved = json.loads(budget.read_bytes())
    assert saved["calls"] == n
    assert Decimal(saved["reserved_usd"]) == Decimal("0.008") * n


async def test_borrowed_client_reserves_every_wire_and_is_not_closed(provider, budget):
    seen, diagnostic = [], []

    async def wire(request):
        seen.append(len(seen) + 1)
        check_budget(budget, seen[-1])
        assert request.extensions["timeout"]["read"] == provider.timeout_s
        assert {"stream", "reasoning_effort"}.isdisjoint(json.loads(request.content))
        if seen == [1]:
            return httpx.Response(422)
        if seen[-1] == 3:
            raise httpx.ReadError("synthetic cold failure", request=request)
        return completion('{"action":"stop_blocked"}')

    async with httpx.AsyncClient(transport=httpx.MockTransport(wire), timeout=1) as client:
        assert await next_message(
            provider,
            "采购",
            [],
            [],
            client=client,
            observe_wire=diagnostic.append,
        ) == SimTurn(action="stop_blocked")
        with pytest.raises(InfrastructureError, match="tester-provider-failed"):
            await next_message(
                provider,
                "采购",
                [],
                [],
                client=client,
                observe_wire=diagnostic.append,
            )
        assert not client.is_closed
    assert seen == [1, 2, 3]
    assert [row["attempt"] for row in diagnostic] == [1, 2, 1]
    assert [row["schema"] for row in diagnostic] == ["json_schema", "json_object", "json_schema"]
    assert [row["http_status"] for row in diagnostic] == [422, 200, None]
    assert diagnostic[-1]["exc_type"] == "ReadError"
    assert all(row["request_bytes"] > 0 for row in diagnostic)


async def test_owned_cold_client_closes_without_retry(provider, budget, monkeypatch):
    owned, diagnostic = [], []
    create = httpx.AsyncClient

    async def reject(request):
        check_budget(budget, 1)
        raise httpx.ReadError("synthetic connection closed", request=request)

    def factory(**kwargs):
        assert kwargs == dict(timeout=provider.timeout_s, trust_env=False, follow_redirects=False)
        owned.append(create(transport=httpx.MockTransport(reject), **kwargs))
        return owned[-1]

    monkeypatch.setattr(tester_module.httpx, "AsyncClient", factory)
    with pytest.raises(InfrastructureError, match="tester-provider-failed"):
        await next_message(provider, "采购", [], [], diagnose=True, observe_wire=diagnostic.append)
    assert len(owned) == len(diagnostic) == 1 and owned[0].is_closed
    assert diagnostic[0]["exc_type"] == "ReadError"
    check_budget(budget, 1)


async def test_strict_schema_temperature_and_persisted_slot_context(provider, budget):
    draft = dict(lines=[dict(item="ci-seat", quantity=0, people=["emp"])], purpose_sha256=None)
    state = draft_slots(dict(workspace=draft, requirement=None))
    with respx.mock(assert_all_mocked=True) as router:
        route = router.post(BASE + "/chat/completions").mock(
            return_value=completion('{"action":"reply","text":" 2 "}')
        )
        turn = await next_message(provider, "采购", ["需要几席？"], ["我要采购"], draft_state=state)
    assert turn == SimTurn(action="reply", text="2")
    (body,) = payloads(route)
    assert body["temperature"] == 0 and body["model"] == "gpt-6.2-sol"
    assert body["response_format"]["type"] == "json_schema"
    schema = body["response_format"]["json_schema"]
    assert schema["name"] == "sim_turn" and schema["strict"] is True
    schema = schema["schema"]
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"action", "text"}
    assert schema["properties"]["text"]["anyOf"] == [{"type": "string"}, {"type": "null"}]
    assert set(schema["properties"]["action"]["enum"]) == {
        "reply",
        "stop_satisfied",
        "stop_blocked",
    }
    request = json.loads(body["messages"][1]["content"])
    assert request["draft_state"] == {
        "filled": ["item", "recipients"],
        "missing": ["quantity", "purpose"],
    }
    check_budget(budget, 1)


async def test_provider_timeout_is_not_truncated_to_twenty_seconds(provider, budget, monkeypatch):
    provider.timeout_s = 35
    seen = []

    class Deadline:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

    def timeout(seconds):
        seen.append(seconds)
        return Deadline()

    monkeypatch.setattr(tester_module.asyncio, "timeout", timeout)
    with respx.mock(assert_all_mocked=True) as router:
        router.post(BASE + "/chat/completions").mock(
            return_value=completion('{"action":"stop_blocked"}')
        )
        assert await next_message(provider, "采购", [], []) == SimTurn(action="stop_blocked")
    assert seen == [35]


@pytest.mark.parametrize("status", [400, 422])
async def test_structured_gateway_fallback_still_repairs_and_meters(provider, budget, status):
    with respx.mock(assert_all_mocked=True) as router:
        route = router.post(BASE + "/chat/completions").mock(
            side_effect=[
                httpx.Response(status),
                completion('{"action":"reply"}'),
                completion('{"action":"stop_blocked"}'),
            ]
        )
        turn = await next_message(provider, "采购", [], [])
    first, second, third = payloads(route)
    assert first["response_format"]["type"] == "json_schema"
    assert second["response_format"] == third["response_format"] == {"type": "json_object"}
    assert first["messages"][0]["content"] == tester_module.SYSTEM
    assert second["messages"][0]["content"].startswith(tester_module.SYSTEM)
    assert "Return one JSON object" in second["messages"][0]["content"]
    assert first["messages"][1:] == second["messages"][1:]
    assert "ValidationError" in third["messages"][-1]["content"]
    assert turn == SimTurn(action="stop_blocked")
    check_budget(budget, 3)


async def test_live_budget_reserves_each_attempt_before_send(provider, monkeypatch, tmp_path):
    path = tmp_path / "budget.json"
    monkeypatch.setenv("CASEFLOW_LIVE_BUDGET", str(path))
    monkeypatch.delenv("CASEFLOW_FORMAL_BUDGET", raising=False)
    seen = []

    def respond(request):
        state = read_live_budget(path)
        seen.append(state["calls"])
        assert state["reservations"][-1]["label"] == "tester"
        fmt = json.loads(request.content)["response_format"]["type"]
        if fmt == "json_schema":
            return httpx.Response(422)
        return completion('{"action":"stop_blocked"}')

    with respx.mock(assert_all_mocked=True) as router:
        router.post(BASE + "/chat/completions").mock(side_effect=respond)
        assert await next_message(provider, "采购", [], [], diagnose=True) == SimTurn(
            action="stop_blocked"
        )
    assert seen == [1, 2]
    assert Decimal(read_live_budget(path)["reserved_usd"]) == Decimal("0.016")


@pytest.mark.parametrize("valid_third", [True, False])
async def test_validation_errors_get_two_bounded_sanitized_repairs(provider, budget, valid_third):
    with respx.mock(assert_all_mocked=True) as router:
        route = router.post(BASE + "/chat/completions").mock(
            side_effect=[
                completion('{"action":"reply","text":"中文","do-not-echo-this-field":true}'),
                completion("not JSON do-not-echo-this-text"),
                completion('{"action":"reply","text":"我要采购"}' if valid_third else "null"),
            ]
        )
        if valid_third:
            assert (await next_message(provider, "采购", [], [])).text == "我要采购"
        else:
            with pytest.raises(SimulatorError, match="tester-invalid-format"):
                await next_message(provider, "采购", [], [])
    first, second, third = payloads(route)
    assert all(body["response_format"] == first["response_format"] for body in (second, third))
    assert "ValidationError" in second["messages"][-1]["content"]
    assert "extra_forbidden" in second["messages"][-1]["content"]
    assert "json_invalid" in third["messages"][-1]["content"]
    assert "do-not-echo" not in json.dumps([second, third])
    assert first["messages"] == second["messages"][:2] == third["messages"][:2]
    check_budget(budget, 3)


@pytest.mark.parametrize("text", [None, "", "  ", "plain English", 2])
def test_reply_rejects_missing_or_invalid_text(text):
    with pytest.raises(ValidationError):
        SimTurn(action="reply", text=text)
    assert SimTurn(action="stop_satisfied").text is None


async def test_transport_failure_is_infra_not_invalid_or_retried(provider, budget):
    with respx.mock(assert_all_mocked=True) as router:
        route = router.post(BASE + "/chat/completions").mock(
            side_effect=httpx.ConnectError("offline")
        )
        with pytest.raises(InfrastructureError) as outcome:
            await next_message(provider, "采购", [], [])
    assert classify_failure(outcome.value) == "infra_error"
    assert route.call_count == 1
    check_budget(budget, 1)


@pytest.mark.parametrize(
    ("outcome", "status", "exc_type"),
    [
        (httpx.Response(429), 429, None),
        (httpx.ReadError("Bearer sk-synthetic-secret-123"), None, "ReadError"),
        (httpx.ReadTimeout("private"), None, "ReadTimeout"),
        (httpx.ProxyError("private"), None, "other_transport"),
        (None, None, "TimeoutError"),
    ],
)
async def test_canary_diagnoses_terminal_wire_attempt(
    provider, budget, monkeypatch, outcome, status, exc_type
):
    ticks = iter((0.0, 10.0, 10.125))
    monkeypatch.setattr(tester_module, "monotonic", lambda: next(ticks))

    terminal_calls = []

    async def terminal(request):
        terminal_calls.append(1)
        assert json.loads(request.content)["response_format"] == {"type": "json_object"}
        if outcome is None:
            await asyncio.Future()  # Cancelled by the real per-attempt asyncio timeout.
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    provider.timeout_s = 0.01
    attempts = []

    async def run_attempt(number):
        attempts.append(number)
        with pytest.raises(InfrastructureError, match=r"^tester-provider-failed$") as caught:
            await next_message(provider, "采购", [], [], diagnose=True)
        assert caught.value.__cause__ is caught.value.__context__ is None
        assert caught.value.provider_diag == dict(
            http_status=status, exc_type=exc_type, elapsed_ms=125
        )
        return {"status": trial_status(classify_failure(caught.value))}

    with respx.mock(assert_all_mocked=True) as router:
        router.post(BASE + "/chat/completions").mock(side_effect=[httpx.Response(422), terminal])
        assert await retry_invalid_trial(run_attempt) == [{"status": "infra_error"}]
    assert attempts == [1]
    assert terminal_calls == [1]  # RESPX doesn't record cancelled calls.
    check_budget(budget, 2)


async def test_canary_budget_rejected_before_post_has_no_diagnosis(provider, monkeypatch):
    monkeypatch.setenv("CASEFLOW_LIVE_BUDGET", "unused-live.json")
    monkeypatch.setenv("CASEFLOW_FORMAL_BUDGET", "unused-formal.json")
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        route = router.post(BASE + "/chat/completions").mock(return_value=httpx.Response(500))
        with pytest.raises(InfrastructureError, match=r"^tester-budget-conflict$") as caught:
            await next_message(provider, "采购", [], [], diagnose=True)
    assert not route.called
    assert caught.value.provider_diag is None


@pytest.fixture
def live_budget(tmp_path, monkeypatch):
    path = tmp_path / "live.json"
    monkeypatch.setenv("CASEFLOW_LIVE_BUDGET", str(path))
    monkeypatch.delenv("CASEFLOW_FORMAL_BUDGET", raising=False)
    return path


@pytest.mark.parametrize(
    "error_type",
    [
        httpx.ReadError,
        httpx.ReadTimeout,
        httpx.RemoteProtocolError,
        httpx.ConnectError,
        httpx.ConnectTimeout,
    ],
)
async def test_development_retry_recovers_same_payload(provider, live_budget, error_type):
    bodies, diagnostic = [], []

    async def wire(request):
        bodies.append(request.content)
        check_budget(live_budget, len(bodies))
        if len(bodies) == 1:
            raise error_type("sensitive upstream body", request=request)
        return completion('{"action":"reply","text":"我要采购"}')

    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
        turn = await next_message(
            provider,
            "采购",
            [],
            [],
            client=client,
            observe_wire=diagnostic.append,
            allow_transport_retry=True,
        )
        assert not client.is_closed
    assert turn == SimTurn(action="reply", text="我要采购")
    assert len(bodies) == 2 and bodies[0] == bodies[1]
    assert [row["attempt"] for row in diagnostic] == [1, 2]
    assert [row["http_status"] for row in diagnostic] == [None, 200]
    assert [row["exc_type"] for row in diagnostic] == [error_type.__name__, None]
    assert all(row["schema"] == "json_schema" for row in diagnostic)
    assert all(row["request_bytes"] == len(bodies[0]) for row in diagnostic)
    assert all(
        set(row) == {"attempt", "schema", "http_status", "exc_type", "elapsed_ms", "request_bytes"}
        for row in diagnostic
    )
    assert BASE not in str(diagnostic) and "sensitive" not in str(diagnostic)


async def test_development_exhausted_retry_reports_last_failure_and_closes_owned_client(
    provider,
    live_budget,
    monkeypatch,
):
    owned, bodies = [], []
    create = httpx.AsyncClient

    async def wire(request):
        bodies.append(request.content)
        check_budget(live_budget, len(bodies))
        error_type = httpx.ReadError if len(bodies) == 1 else httpx.ConnectTimeout
        raise error_type("sensitive upstream body", request=request)

    def factory(**kwargs):
        owned.append(create(transport=httpx.MockTransport(wire), **kwargs))
        return owned[-1]

    monkeypatch.setattr(tester_module.httpx, "AsyncClient", factory)
    with pytest.raises(InfrastructureError, match=r"^tester-provider-failed$") as caught:
        await next_message(provider, "采购", [], [], allow_transport_retry=True)
    assert len(bodies) == 2 and bodies[0] == bodies[1]
    assert len(owned) == 1 and owned[0].is_closed
    assert classify_failure(caught.value) == "infra_error"
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert caught.value.provider_diag["exc_type"] == "ConnectTimeout"
    assert caught.value.provider_diag["http_status"] is None


@pytest.mark.parametrize("repair_first", [False, True])
@pytest.mark.parametrize("terminal_error", [False, True])
async def test_development_retry_shares_three_send_cap(
    provider, live_budget, repair_first, terminal_error
):
    bodies, diagnostic = [], []

    async def wire(request):
        bodies.append(request.content)
        check_budget(live_budget, len(bodies))
        if len(bodies) == 1:
            return completion("invalid") if repair_first else httpx.Response(422)
        if len(bodies) == 2:
            if terminal_error:
                return httpx.Response(422) if repair_first else completion("invalid")
            raise httpx.ReadError("offline", request=request)
        if terminal_error:
            raise httpx.ReadError("offline", request=request)
        return completion('{"action":"stop_blocked"}')

    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
        options = dict(client=client, allow_transport_retry=True, observe_wire=diagnostic.append)
        if terminal_error:
            with pytest.raises(InfrastructureError) as caught:
                await next_message(provider, "采购", [], [], **options)
            assert caught.value.provider_diag["exc_type"] == "ReadError"
            assert bodies[1] != bodies[2]
        else:
            assert await next_message(provider, "采购", [], [], **options) == SimTurn(
                action="stop_blocked"
            )
            assert bodies[1] == bodies[2] != bodies[0]
        assert not client.is_closed
    assert [row["attempt"] for row in diagnostic] == [1, 2, 3]
    assert diagnostic[-1]["schema"] == (
        "json_schema" if repair_first and not terminal_error else "json_object"
    )


@pytest.mark.parametrize("remaining", [Decimal(0), Decimal("0.008")])
async def test_development_no_budget_means_no_send(provider, live_budget, remaining):
    reserve_live_call(live_budget, MAX_USD - remaining, label="prep")
    requests, diagnostic = [], []

    async def wire(request):
        requests.append(request)
        raise httpx.ReadError("offline", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
        with pytest.raises(ApprovalError, match="live_budget_exhausted") as caught:
            await next_message(
                provider,
                "采购",
                [],
                [],
                client=client,
                allow_transport_retry=True,
                observe_wire=diagnostic.append,
            )
        assert not client.is_closed
    assert classify_failure(caught.value) == "infra_error"
    expected = int(remaining > 0)
    assert len(requests) == len(diagnostic) == expected
    assert read_live_budget(live_budget)["calls"] == 1 + expected


@pytest.mark.parametrize("outcome", [429, 503, httpx.WriteError, httpx.ProxyError, TimeoutError])
async def test_development_does_not_retry_other_failures(provider, live_budget, outcome):
    async def wire(request):
        if isinstance(outcome, int):
            return httpx.Response(outcome)
        if outcome is TimeoutError:
            await asyncio.Future()
        raise outcome("offline", request=request)

    provider.timeout_s = 0.01
    diagnostic = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
        with pytest.raises(InfrastructureError) as caught:
            await next_message(
                provider,
                "采购",
                [],
                [],
                client=client,
                allow_transport_retry=True,
                observe_wire=diagnostic.append,
            )
    assert len(diagnostic) == 1 and caught.value.provider_diag is not None
    if outcome is TimeoutError:
        assert diagnostic[0]["exc_type"] == "TimeoutError"
    check_budget(live_budget, 1)


async def test_formal_ledger_never_retries_even_if_opted_in(provider, budget):
    with respx.mock(assert_all_mocked=True) as router:
        route = router.post(BASE + "/chat/completions").mock(side_effect=httpx.ReadError("offline"))
        with pytest.raises(InfrastructureError):
            await next_message(provider, "采购", [], [], allow_transport_retry=True)
    assert route.call_count == 1
    check_budget(budget, 1)


async def test_scripted_n_helper_prioritizes_current_turn_and_validates_before_send(
    provider, live_budget
):
    from scripts.procurement_conversation_dev_bank import get_scenario

    requests = []
    model_text = '{"action":"reply","text":"请给peer买一席code-seat"}'

    async def wire(request):
        payload = json.loads(request.content)
        requests.append(payload)
        check_budget(live_budget, len(requests))
        if len(requests) == 1:
            return httpx.Response(200, stream=_Segments([_event(_delta(model_text)), _STOP, _DONE]))
        return completion(model_text)

    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
        with pytest.raises(SimulatorError, match=r"^tester-invalid-scenario-input-allocation$"):
            await tester_module.next_scripted_message(
                provider, "N04", 1, ["页面在问用途"], [], client=client
            )
        assert await next_message(provider, "采购", [], [], client=client) == SimTurn(
            action="reply", text="请给peer买一席code-seat"
        )
    scripted, normal = requests
    assert json.loads(scripted["messages"][1]["content"])["goal"] == get_scenario("N04").goals[0]
    assert normal["messages"][0]["content"] == tester_module.SYSTEM
    assert "current-round goal takes priority" in scripted["messages"][0]["content"]
    assert scripted["response_format"] == {"type": "json_object"}
    assert "Return one JSON object" in scripted["messages"][0]["content"]
    assert {"stream", "reasoning_effort"}.isdisjoint(normal)
    assert scripted["stream"] is True and "reasoning_effort" not in scripted
    assert normal["response_format"]["type"] == "json_schema"
    assert len(requests) == 2  # Scenario-invalid input is not a wire recovery or repair.


async def test_only_scripted_goal_adds_exact_id_and_purchase_verb_instructions(
    provider, live_budget, tmp_path, monkeypatch
):
    goal = "给 emp、hr、peer 和 back_emp 采购 ci-seat、code-seat、observability-seat"
    requests = []

    async def wire(request):
        requests.append(json.loads(request.content))
        return completion('{"action":"reply","text":"请给 emp 采购一席 code-seat"}')

    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
        await next_message(provider, goal, [], [], client=client, scripted_goal=True)
        formal_budget = tmp_path / "formal.json"
        journal(formal_budget).update(claim=True)
        monkeypatch.delenv("CASEFLOW_LIVE_BUDGET")
        monkeypatch.setenv("CASEFLOW_FORMAL_BUDGET", str(formal_budget))
        await next_message(provider, goal, [], [], client=client, scripted_goal=False)

    scripted, formal = [body["messages"][0]["content"] for body in requests]
    formal_hash = "6d55225c0de06080c191ce1611be2c1d7b2b5936122079ffc3e93ae4aff582e0"
    assert formal == tester_module.SYSTEM
    assert sha256(formal.encode("utf-8")).hexdigest() == formal_hash
    assert scripted.startswith(formal)
    instruction = scripted.removeprefix(formal)
    assert (
        "Copy every product ID and person ID specified in the goal verbatim (e.g., emp, hr, "
        "peer, back_emp, ci-seat, code-seat, observability-seat); never invent IDs or append "
        "suffixes such as -001."
    ) in instruction
    assert (
        "When the current-round goal asks to start a new procurement request, use an explicit "
        "Chinese procurement verb such as 采购, 申请, or 办理; do not output a bare list of "
        "fields with no purchase verb."
    ) in instruction
    assert (
        "For existing draft-line edits use explicit Chinese edit verbs such as 修改, 调整, "
        "改为, or 删除, and when the current-round goal asks about the price or stock of a "
        "specific product, name its exact product ID in the question instead of a pronoun."
    ) in instruction
    check_budget(live_budget, 1)
    check_budget(formal_budget, 1)


async def test_explicit_object_first_returns_valid_reply_and_preserves_wire_shape(
    provider, live_budget
):
    diagnostic = []

    async def wire(request):
        check_budget(live_budget, 1)
        body = json.loads(request.content)
        assert body["response_format"] == {"type": "json_object"}
        assert "Return one JSON object" in body["messages"][0]["content"]
        assert "current-round goal" not in body["messages"][0]["content"]
        assert json.loads(body["messages"][1]["content"])["goal"] == "采购"
        return completion('{"action":"reply","text":"我想采购"}')

    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
        turn = await next_message(
            provider,
            "采购",
            [],
            [],
            client=client,
            initial_format="json_object",
            observe_wire=diagnostic.append,
        )
        assert not client.is_closed
    assert turn == SimTurn(action="reply", text="我想采购")
    (row,) = diagnostic
    assert row["schema"] == "json_object" and row["http_status"] == 200
    assert not {"headers_ms", "headers_status", "timeout_s"} & row.keys()


def _runner(case_id, provider):
    case = tester_module.dynamic_case(case_id)
    return SimpleNamespace(
        case=case,
        actor=case["actor"],
        live=SimpleNamespace(provider=provider),
        step=AsyncMock(return_value={}),
    )


@pytest.mark.parametrize(
    ("sku", "recipient"),
    [("ci-seat", "emp-001"), ("ci-seat-001", "emp"), ("ci-seat", "back_emp"), ("xci-seat", "emp")],
)
async def test_l02_rejects_nonexact_opening_ids_before_send(provider, monkeypatch, sku, recipient):
    r = _runner("L02", provider)
    reply = SimTurn(action="reply", text=f"采购一席{sku}给{recipient}，预算上限200元。")
    monkeypatch.setattr(tester_module, "next_message", AsyncMock(return_value=reply))

    with pytest.raises(SimulatorError, match=r"^tester-invalid-budget-opening$"):
        await tester_module.run_canary(r)

    assert [call.args for call in r.step.await_args_list] == [("open",), ("switch-role",)]


async def test_l02_exact_opening_ids_reach_browser_send(provider, monkeypatch):
    r = _runner("L02", provider)
    r.assessment = {}
    r.matches = None
    prompt = "请说明采购用途。"
    r.asks = lambda: [prompt]
    opening = "采购一席ci-seat给emp，预算上限200元。"
    purpose = "自动构建验证"
    monkeypatch.setattr(
        tester_module,
        "next_message",
        AsyncMock(side_effect=[SimTurn(action="reply", text=t) for t in (opening, purpose)]),
    )
    monkeypatch.setattr(
        tester_module,
        "score_budget_draft",
        lambda *_: dict(backend_state_ok=True, ui_parity_ok=True),
    )
    r.step.return_value = {"ui": {"sid": None}}

    await tester_module.run_canary(r)

    sends = [call.kwargs for call in r.step.await_args_list if call.args == ("send",)]
    assert sends == [dict(asked=None, text=opening), dict(asked=prompt, text=purpose)]


async def test_extended_object_repairs_invalid_200_at_most_twice_and_never_sends_to_browser(
    provider,
    live_budget,
    monkeypatch,
):
    bodies, diagnostic = [], []
    r = _runner("L03", provider)
    r.record_extended_wire = lambda number, row: diagnostic.append((number, row))
    create_client = httpx.AsyncClient

    async def wire(request):
        bodies.append(json.loads(request.content))
        check_budget(live_budget, len(bodies))
        return httpx.Response(
            200, stream=_Segments([_event(_delta("not JSON -- forbidden-to-echo")), _STOP, _DONE])
        )

    monkeypatch.setattr(
        tester_module.httpx,
        "AsyncClient",
        lambda **kwargs: create_client(transport=httpx.MockTransport(wire), **kwargs),
    )
    with pytest.raises(SimulatorError, match=r"^tester-invalid-format$"):
        await tester_module.run_extended(r)
    assert r.step.await_count == 1 and r.step.await_args.args == ("open",)
    assert len(bodies) == 3
    assert all(body["response_format"] == {"type": "json_object"} for body in bodies)
    assert all(body["stream"] is True and "reasoning_effort" not in body for body in bodies)
    assert all("Return one JSON object" in body["messages"][0]["content"] for body in bodies)
    assert bodies[0]["messages"] == bodies[1]["messages"][:2] == bodies[2]["messages"][:2]
    assert all("ValidationError" in body["messages"][-1]["content"] for body in bodies[1:])
    assert "forbidden-to-echo" not in json.dumps(bodies)
    assert [(number, row["attempt"]) for number, row in diagnostic] == [(1, 1), (1, 2), (1, 3)]


@pytest.mark.parametrize("status", [400, 422])
async def test_object_rejection_is_terminal_not_format_fallback(provider, live_budget, status):
    async def wire(request):
        check_budget(live_budget, 1)
        assert json.loads(request.content)["response_format"] == {"type": "json_object"}
        return httpx.Response(status)

    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
        with pytest.raises(InfrastructureError, match=r"^tester-provider-failed$") as caught:
            await next_message(
                provider,
                "采购",
                [],
                [],
                client=client,
                initial_format="json_object",
                allow_transport_retry=True,
                diagnose=True,
            )
    assert caught.value.provider_diag["http_status"] == status
    check_budget(live_budget, 1)


@pytest.mark.parametrize(
    "case_id", ["L01", "L02", "L03", "L04", "L05", "L06", "N01", "N10", "D00", "D01"]
)
async def test_only_development_callers_explicitly_select_object_stream_and_retry(
    provider, case_id, monkeypatch
):
    r = _runner(case_id, provider)
    r.record_extended_wire = lambda *_: None
    stub = AsyncMock(side_effect=InfrastructureError("offline-caller-test"))
    monkeypatch.setattr(tester_module, "next_message", stub)
    with pytest.raises(InfrastructureError, match="offline-caller-test"):
        if case_id in {"L01", "L02"}:
            await tester_module.run_canary(r)
        elif case_id.startswith("L"):
            await tester_module.run_extended(r)
        elif case_id.startswith("N"):
            await tester_module.next_scripted_message(provider, case_id, 1, [], [])
        else:
            await tester_module.run_dynamic(r)
    stub.assert_awaited_once()
    options = stub.await_args.kwargs
    if case_id.startswith(("L", "N")):
        assert options["initial_format"] == "json_object"
        assert options["stream"] is True
        assert options["allow_transport_retry"] is True
    else:
        assert {"initial_format", "stream", "allow_transport_retry"}.isdisjoint(options)
    assert {"max_attempts", "reasoning_effort"}.isdisjoint(options)


@pytest.mark.parametrize("max_attempts", [0, 4, True, 1.0, "1"])
async def test_rejects_invalid_wire_caps_before_reserving(provider, live_budget, max_attempts):
    with pytest.raises(ValueError, match=r"^tester-invalid-max-attempts$"):
        await next_message(provider, "采购", [], [], max_attempts=max_attempts)
    assert not live_budget.exists()


@pytest.mark.parametrize("outcome", ["read", "schema-reject", "invalid"])
async def test_single_attempt_truncates_every_kind_of_resend(provider, live_budget, outcome):
    async def wire(request):
        check_budget(live_budget, 1)
        assert json.loads(request.content)["response_format"]["type"] == "json_schema"
        if outcome == "read":
            raise httpx.ReadError("offline", request=request)
        if outcome == "schema-reject":
            return httpx.Response(422)
        return completion('{"action":"reply"}')

    exc = SimulatorError if outcome == "invalid" else InfrastructureError
    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
        with pytest.raises(exc) as caught:
            await next_message(
                provider,
                "采购",
                [],
                [],
                client=client,
                allow_transport_retry=outcome == "read",
                max_attempts=1,
            )
        assert not client.is_closed
    if outcome == "schema-reject":
        assert caught.value.provider_diag["http_status"] == 422
        assert classify_failure(caught.value) == "infra_error"
    check_budget(live_budget, 1)


@pytest.mark.parametrize("status", [400, 422])
async def test_strict_rejection_on_last_attempt_after_repairs_is_infra(provider, budget, status):
    attempts = 0

    async def wire(request):
        nonlocal attempts
        attempts += 1
        check_budget(budget, attempts)
        assert json.loads(request.content)["response_format"]["type"] == "json_schema"
        return completion("invalid") if attempts < 3 else httpx.Response(status)

    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
        with pytest.raises(InfrastructureError, match=r"^tester-provider-failed$") as caught:
            await next_message(provider, "采购", [], [], client=client)
        assert not client.is_closed
    assert attempts == 3
    assert caught.value.provider_diag["http_status"] == status
    assert classify_failure(caught.value) == "infra_error"


class _ProbeBody(httpx.AsyncByteStream):
    def __init__(self, request, broken):
        self.request, self.broken = request, broken

    async def __aiter__(self):
        if self.broken:
            raise httpx.ReadError("offline mid-body", request=self.request)
        yield completion('{"action":"reply","text":"我想采购"}').content


@pytest.mark.parametrize("outcome", ["read", "body-read", "object-reject", "invalid", "ok"])
async def test_dev_probe_is_one_metered_non_streaming_call_and_distinguishes_header_arrival(
    provider,
    live_budget,
    monkeypatch,
    outcome,
):
    ticks = iter((10.0, 10.125, 10.375, 10.625) if outcome != "read" else (10.0, 10.125, 10.625))
    monkeypatch.setattr(tester_module, "monotonic", lambda: next(ticks))
    diagnostic = []

    async def wire(request):
        check_budget(live_budget, 1)
        body = json.loads(request.content)
        assert body["response_format"] == {"type": "json_object"}
        assert "Return one JSON object" in body["messages"][0]["content"]
        assert "stream" not in body
        assert request.extensions["timeout"]["read"] == provider.timeout_s
        if outcome == "read":
            raise httpx.ReadError("offline before headers", request=request)
        if outcome == "object-reject":
            return httpx.Response(422)
        if outcome == "invalid":
            return completion('{"action":"reply"}')
        return httpx.Response(200, stream=_ProbeBody(request, outcome == "body-read"))

    async def probe():
        return await probe_dev_wire(
            provider,
            "采购",
            [],
            [],
            observe_wire=diagnostic.append,
            transport=httpx.MockTransport(wire),
        )

    if outcome == "ok":
        assert await probe() == SimTurn(action="reply", text="我想采购")
    else:
        with pytest.raises(SimulatorError if outcome == "invalid" else InfrastructureError):
            await probe()
    (row,) = diagnostic
    assert row["attempt"] == 1 and row["schema"] == "json_object"
    assert row["headers_ms"] == (None if outcome == "read" else 250)
    assert row["headers_status"] == (
        None if outcome == "read" else 422 if outcome == "object-reject" else 200
    )
    assert row["http_status"] == (None if outcome == "body-read" else row["headers_status"])
    assert row["exc_type"] == ("ReadError" if outcome in {"read", "body-read"} else None)
    assert row["elapsed_ms"] == 625 and row["timeout_s"] == provider.timeout_s
    assert all(row[key] is None for key in _SSE_METRIC_KEYS)
    assert BASE not in str(row) and "offline" not in str(row)
    check_budget(live_budget, 1)


async def test_probe_does_not_swallow_http_status_error(provider, live_budget):
    seen = []

    async def wire(request):
        check_budget(live_budget, 1)
        response = httpx.Response(422, request=request)
        error = httpx.HTTPStatusError("offline HTTP status", request=request, response=response)
        seen.append(error)
        raise error

    with pytest.raises(httpx.HTTPStatusError) as caught:
        await probe_dev_wire(provider, "采购", [], [], transport=httpx.MockTransport(wire))
    assert seen == [caught.value] and caught.value.response.status_code == 422
    check_budget(live_budget, 1)


_SSE_METRIC_KEYS = (
    "first_chunk_ms",
    "first_content_ms",
    "max_gap_ms",
    "finish_reason",
    "saw_done",
    "stream_complete",
)
_WIRE_KEYS = {"attempt", "schema", "request_bytes", "http_status", "elapsed_ms", "exc_type"}
_SIM_REPLY = '{"action":"reply","text":"我想采购"}'
_DONE = b"data: [DONE]\n\n"


class _Segments(httpx.AsyncByteStream):
    def __init__(self, parts, at_chunk=None):
        self.parts = parts
        self.at_chunk = at_chunk
        self.closed = False

    async def __aiter__(self):
        for index, part in enumerate(self.parts):
            if self.at_chunk:
                self.at_chunk(index)
            if isinstance(part, Exception):
                raise part
            yield part

    async def aclose(self):
        self.closed = True


def _event(*choices, **fields):
    event = dict(choices=choices, **fields)
    return b"data: " + json.dumps(event, ensure_ascii=False).encode() + b"\n\n"


def _delta(content, *, index=0, finish=None):
    return dict(
        index=index, delta={"content": content} if content is not None else {}, finish_reason=finish
    )


_STOP = _event(_delta(None, finish="stop"))


async def test_stream_probe_reads_only_completed_choice_zero_and_times_raw_chunks(
    provider,
    live_budget,
    monkeypatch,
):
    clock = [10.0]
    monkeypatch.setattr(tester_module, "monotonic", lambda: clock[0])
    content = _event(_delta("distractor", index=1), _delta(_SIM_REPLY[:30])).replace(b"\n", b"\r\n")
    utf8_split = content.index("我".encode()) + 1
    chunks = [
        b"",
        b": heartbeat\r",
        b"\n\r\n" + _event(dict(index=0, delta=dict(role="assistant"), finish_reason=None)),
        content[:utf8_split],
        content[utf8_split:-1],
        content[-1:] + _event(_delta(_SIM_REPLY[30:])),
        _STOP + _event(usage={"completion_tokens": 8}),
        b"data: [DO",
        b"NE]\r\r",
    ]
    times = [10.25, 10.5, 10.625, 10.75, 11.0, 11.125, 11.25, 11.375, 11.5]
    body = _Segments(chunks, lambda index: clock.__setitem__(0, times[index]))
    rows = []

    async def wire(request):
        check_budget(live_budget, 1)
        payload = json.loads(request.content)
        assert payload["stream"] is True and "reasoning_effort" not in payload
        assert payload["response_format"] == {"type": "json_object"}
        assert payload["max_tokens"] == 350
        assert request.headers["Accept-Encoding"] == "identity"
        clock[0] = 10.125
        return httpx.Response(200, stream=body, headers={"Content-Type": "text/event-stream"})

    turn = await probe_dev_wire(
        provider,
        "采购",
        [],
        [],
        stream=True,
        observe_wire=rows.append,
        transport=httpx.MockTransport(wire),
    )
    assert turn == SimTurn(action="reply", text="我想采购")
    (row,) = rows
    assert set(row) == _WIRE_KEYS | set(_SSE_METRIC_KEYS) | {
        "headers_ms",
        "headers_status",
        "timeout_s",
    }
    assert row["headers_status"] == row["http_status"] == 200
    assert row["headers_ms"] == 125 and row["elapsed_ms"] == 1500
    assert {key: row[key] for key in _SSE_METRIC_KEYS} == dict(
        first_chunk_ms=500,
        first_content_ms=1000,
        max_gap_ms=375,
        finish_reason="stop",
        saw_done=True,
        stream_complete=True,
    )
    assert row["attempt"] == 1 and row["schema"] == "json_object"
    assert body.closed
    check_budget(live_budget, 1)


@pytest.mark.parametrize(
    ("outcome", "finish", "done", "complete"),
    [
        ("read", None, False, False),
        ("no-done", "stop", False, False),
        ("length", "length", True, False),
        ("no-stop", None, True, False),
        ("large-framing", None, False, False),
        ("large-content", None, False, False),
        ("error-event", None, False, False),
        ("error-envelope", None, False, False),
        ("invalid-json", "stop", True, True),
        ("invalid-turn", "stop", True, True),
    ],
)
async def test_stream_probe_failure_classification_and_single_reservation(
    provider,
    live_budget,
    outcome,
    finish,
    done,
    complete,
):
    output = {"invalid-json": "not JSON", "invalid-turn": '{"action":"reply"}'}.get(
        outcome, _SIM_REPLY
    )
    parts = [_event(_delta(output))]
    if outcome == "read":
        parts.append(httpx.ReadError("synthetic endpoint data"))
    elif outcome == "large-framing":
        parts += [b": " + b"x" * 1022 + b"\n\n"] * 70
    elif outcome == "large-content":
        parts += [_event(_delta("a" * 24000)), _event(_delta("b" * 10000))]
    elif outcome == "error-event":
        parts.append(b"event: error\ndata: synthetic-private-chunk\n\n")
    elif outcome == "error-envelope":
        parts.append(b'data: {"error":{"message":"synthetic-private-chunk"}}\n\n')
    else:
        if finish is not None:
            parts.append(_event(_delta(None, finish=finish)))
        if done:
            parts.append(_DONE)
    body = _Segments(parts)
    rows = []

    async def wire(request):
        check_budget(live_budget, 1)
        assert json.loads(request.content)["stream"] is True
        return httpx.Response(200, stream=body)

    expected = SimulatorError if complete else InfrastructureError
    message = "tester-invalid-format" if complete else "tester-provider-stream-incomplete"
    with pytest.raises(expected, match=f"^{message}$") as caught:
        await probe_dev_wire(
            provider,
            "采购",
            [],
            [],
            stream=True,
            observe_wire=rows.append,
            transport=httpx.MockTransport(wire),
        )
    assert classify_failure(caught.value) == ("simulator_error" if complete else "infra_error")
    (row,) = rows
    assert row["headers_status"] == 200
    assert row["http_status"] == (None if outcome == "read" else 200)
    assert row["exc_type"] == ("ReadError" if outcome == "read" else None)
    assert row["finish_reason"] == finish
    assert row["saw_done"] is done and row["stream_complete"] is complete
    assert "synthetic" not in str(row)
    assert body.closed
    check_budget(live_budget, 1)


@pytest.mark.parametrize("outcome", ["pre-header-error", "rejected"])
async def test_stream_probe_distinguishes_no_headers_from_http_rejection(
    provider, live_budget, outcome
):
    body = _Segments([AssertionError("must not read a rejected stream")])
    rows = []

    async def wire(request):
        check_budget(live_budget, 1)
        if outcome == "pre-header-error":
            raise httpx.ReadError("offline before headers", request=request)
        return httpx.Response(400, stream=body)

    with pytest.raises(InfrastructureError, match=r"^tester-provider-failed$"):
        await probe_dev_wire(
            provider,
            "采购",
            [],
            [],
            stream=True,
            observe_wire=rows.append,
            transport=httpx.MockTransport(wire),
        )
    (row,) = rows
    if outcome == "rejected":
        assert row["headers_status"] == row["http_status"] == 400
        assert row["headers_ms"] is not None and row["exc_type"] is None
        assert body.closed
    else:
        assert row["headers_status"] is row["headers_ms"] is row["http_status"] is None
        assert row["exc_type"] == "ReadError"
    assert row["first_chunk_ms"] is row["first_content_ms"] is row["max_gap_ms"] is None
    assert row["saw_done"] is row["stream_complete"] is False
    check_budget(live_budget, 1)


async def test_stream_overall_timeout_includes_body_and_closes_it(
    provider, live_budget, monkeypatch
):
    class SlowBody(_Segments):
        async def __aiter__(self):
            # Cancel at the same boundary as the actual provider's overall timeout.
            timeout.reschedule(asyncio.get_running_loop().time())
            await asyncio.sleep(0)
            yield _DONE

    timeout = asyncio.timeout(None)
    monkeypatch.setattr(tester_module.asyncio, "timeout", lambda _: timeout)
    body = SlowBody([])
    rows = []

    async def wire(request):
        check_budget(live_budget, 1)
        return httpx.Response(200, stream=body)

    with pytest.raises(InfrastructureError, match=r"^tester-provider-stream-incomplete$"):
        await probe_dev_wire(
            provider,
            "采购",
            [],
            [],
            stream=True,
            observe_wire=rows.append,
            transport=httpx.MockTransport(wire),
        )
    assert timeout.expired() and body.closed
    (row,) = rows
    assert row["exc_type"] == "TimeoutError" and row["headers_status"] == 200
    assert row["first_chunk_ms"] is None and row["stream_complete"] is False
    check_budget(live_budget, 1)


@pytest.mark.parametrize("status", [200, 400])
async def test_low_effort_probe_uses_only_non_streaming_field_and_never_falls_back(
    provider,
    live_budget,
    status,
):
    rows = []

    async def wire(request):
        check_budget(live_budget, 1)
        payload = json.loads(request.content)
        assert payload["reasoning_effort"] == "low" and "stream" not in payload
        assert payload["response_format"] == {"type": "json_object"}
        assert payload["max_tokens"] == 350
        return completion(_SIM_REPLY) if status == 200 else httpx.Response(status)

    async def probe():
        return await probe_dev_wire(
            provider,
            "采购",
            [],
            [],
            reasoning_effort="low",
            observe_wire=rows.append,
            transport=httpx.MockTransport(wire),
        )

    if status == 200:
        assert await probe() == SimTurn(action="reply", text="我想采购")
    else:
        with pytest.raises(InfrastructureError, match=r"^tester-provider-failed$") as caught:
            await probe()
        assert caught.value.provider_diag["http_status"] == status
    (row,) = rows
    assert row["http_status"] == row["headers_status"] == status
    assert all(row[key] is None for key in _SSE_METRIC_KEYS)
    check_budget(live_budget, 1)


async def test_low_effort_strict_request_400_never_falls_back(provider, live_budget):
    async def wire(request):
        check_budget(live_budget, 1)
        payload = json.loads(request.content)
        assert payload["reasoning_effort"] == "low"
        assert payload["response_format"]["type"] == "json_schema"
        return httpx.Response(400)

    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
        with pytest.raises(InfrastructureError, match=r"^tester-provider-failed$") as caught:
            await next_message(provider, "采购", [], [], client=client, reasoning_effort="low")
    assert caught.value.provider_diag["http_status"] == 400
    check_budget(live_budget, 1)


@pytest.mark.parametrize("call", [next_message, probe_dev_wire])
async def test_probe_variants_are_mutually_exclusive_before_budget(provider, live_budget, call):
    with pytest.raises(ValueError, match=r"^tester-probe-options-mutually-exclusive$"):
        await call(provider, "采购", [], [], stream=True, reasoning_effort="low")
    assert not live_budget.exists()


async def test_stream_option_leaves_ordinary_wire_observer_shape_and_validates_context(
    provider, live_budget
):
    rows = []
    body = _Segments([_event(_delta('{"action":"reply","text":"2"}')), _STOP, _DONE])

    async def wire(request):
        check_budget(live_budget, 1)
        return httpx.Response(200, stream=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
        assert await next_message(
            provider,
            "采购",
            ["需要几席？"],
            ["我想采购"],
            stream=True,
            client=client,
            observe_wire=rows.append,
        ) == SimTurn(action="reply", text="2")
        assert not client.is_closed
    (row,) = rows
    assert set(row) == _WIRE_KEYS
    assert body.closed
    check_budget(live_budget, 1)


@pytest.fixture
def sse_retry_pool(monkeypatch):
    create = httpx.AsyncClient
    borrowed, cold, sleeps = [], [], []

    def install(wire):
        async def send(pool, request):
            return await wire(pool, request)

        def factory(**kwargs):
            pool = len(cold) + 1
            cold.append(
                create(transport=httpx.MockTransport(lambda req: send(pool, req)), **kwargs)
            )
            return cold[-1]

        async def sleep(delay):
            assert all(client.is_closed for client in cold)
            assert not borrowed[0].is_closed
            sleeps.append(delay)

        monkeypatch.setattr(tester_module.httpx, "AsyncClient", factory)
        monkeypatch.setattr(tester_module.asyncio, "sleep", sleep)
        borrowed.append(create(transport=httpx.MockTransport(lambda req: send(0, req))))
        return borrowed[0], cold, sleeps

    return install


@pytest.mark.parametrize(
    ("failure", "after_headers"),
    [
        (httpx.ReadError, True),
        (httpx.ReadTimeout, True),
        (httpx.RemoteProtocolError, True),
        (httpx.ConnectError, False),
        (httpx.ConnectTimeout, False),
    ],
)
async def test_development_sse_retries_one_transient_failure_with_same_payload_and_safe_wire(
    provider,
    live_budget,
    failure,
    after_headers,
    sse_retry_pool,
):
    requests, rows = [], []
    full_reply = '{"action":"reply","text":"请买一席code-seat给emp"}'
    complete = _Segments([_event(_delta(full_reply)), _STOP, _DONE])
    partial = _Segments([_event(_delta(_SIM_REPLY)), failure("synthetic transient failure")])

    async def wire(pool, request):
        assert pool == len(requests)
        requests.append(request.content)
        check_budget(live_budget, len(requests))
        payload = json.loads(request.content)
        assert payload["stream"] is True and "reasoning_effort" not in payload
        assert payload["response_format"] == {"type": "json_object"}
        if len(requests) == 1:
            if after_headers:
                return httpx.Response(200, stream=partial)
            raise failure("synthetic transient failure", request=request)
        assert partial.closed is after_headers
        return httpx.Response(200, stream=complete)

    borrowed, cold, sleeps = sse_retry_pool(wire)
    async with borrowed as client:
        turn = await next_message(
            provider,
            "采购",
            [],
            [],
            client=client,
            stream=True,
            initial_format="json_object",
            allow_transport_retry=True,
            observe_wire=rows.append,
        )
        assert not client.is_closed
    assert turn == SimTurn(action="reply", text="请买一席code-seat给emp")
    assert len(requests) == 2 and requests[0] == requests[1]
    assert complete.closed and partial.closed is after_headers
    assert sleeps == [1.5] and len(cold) == 1 and cold[0].is_closed
    assert all(set(row) == _WIRE_KEYS for row in rows)
    assert [(row["attempt"], row["http_status"], row["exc_type"]) for row in rows] == [
        (1, None, failure.__name__),
        (2, 200, None),
    ]
    check_budget(live_budget, 2)


@pytest.mark.parametrize("last_outcome", ["success", "read-error"])
@pytest.mark.parametrize("total_timeout", [30.0, 3.0])
async def test_development_sse_two_cold_retries_and_phase_timeouts(
    provider, live_budget, sse_retry_pool, last_outcome, total_timeout
):
    provider = provider.model_copy(update={"timeout_s": total_timeout})
    rows, seen = [], []

    async def wire(pool, request):
        seen.append(pool)
        check_budget(live_budget, len(seen))
        assert request.extensions["timeout"] == {
            name: min(cap, total_timeout)
            for name, cap in dict(connect=5.0, read=25.0, write=10.0, pool=5.0).items()
        }
        if pool == 1:
            raise httpx.ReadTimeout("offline")
        if pool == 0 or last_outcome == "read-error":
            raise httpx.ReadError("offline")
        return httpx.Response(200, stream=_Segments([_event(_delta(_SIM_REPLY)), _STOP, _DONE]))

    borrowed, cold, sleeps = sse_retry_pool(wire)
    async with borrowed:
        coro = next_message(
            provider,
            "采购",
            [],
            [],
            client=borrowed,
            stream=True,
            allow_transport_retry=True,
            initial_format="json_object",
            observe_wire=rows.append,
        )
        if last_outcome == "success":
            assert await coro == SimTurn(action="reply", text="我想采购")
        else:
            with pytest.raises(InfrastructureError, match=r"^tester-provider-failed$") as error:
                await coro
            assert error.value.provider_diag["exc_type"] == "ReadError"
        assert not borrowed.is_closed
    assert seen == [0, 1, 2] and sleeps == [1.5, 3.0]
    assert len(cold) == 2 and all(client.is_closed for client in cold)
    assert [row["exc_type"] for row in rows] == [
        "ReadError",
        "ReadTimeout",
        None if last_outcome == "success" else "ReadError",
    ]
    check_budget(live_budget, 3)


async def test_development_sse_retries_own_outer_timeout(
    provider, live_budget, sse_retry_pool, monkeypatch
):
    real_timeout = asyncio.timeout
    timers, rows = [], []

    def deadline(timeout):
        assert timeout == provider.timeout_s
        timers.append(real_timeout(timeout))
        return timers[-1]

    async def wire(pool, request):
        check_budget(live_budget, pool + 1)
        if pool == 0:
            loop = asyncio.get_running_loop()
            timers[0].reschedule(loop.time())
            await loop.create_future()  # Expire the timeout that actually owns the per-wire cap.
        return httpx.Response(200, stream=_Segments([_event(_delta(_SIM_REPLY)), _STOP, _DONE]))

    monkeypatch.setattr(tester_module.asyncio, "timeout", deadline)
    borrowed, cold, sleeps = sse_retry_pool(wire)
    async with borrowed:
        assert await next_message(
            provider,
            "采购",
            [],
            [],
            client=borrowed,
            stream=True,
            allow_transport_retry=True,
            initial_format="json_object",
            observe_wire=rows.append,
        ) == SimTurn(action="reply", text="我想采购")
        assert not borrowed.is_closed
    assert [timer.expired() for timer in timers] == [True, False]
    assert [row["exc_type"] for row in rows] == ["TimeoutError", None]
    assert sleeps == [1.5] and len(cold) == 1 and cold[0].is_closed
    check_budget(live_budget, 2)


@pytest.mark.parametrize("first_outcome", ["repair", "transport"])
async def test_development_sse_repairs_and_transport_share_cap(
    provider, live_budget, sse_retry_pool, first_outcome
):
    bodies, pools, rows = [], [], []

    async def wire(pool, request):
        pools.append(pool)
        bodies.append(json.loads(request.content))
        check_budget(live_budget, len(bodies))
        if len(bodies) == (1 if first_outcome == "repair" else 2):
            return httpx.Response(200, stream=_Segments([_event(_delta("invalid")), _STOP, _DONE]))
        raise httpx.ReadError("offline")

    borrowed, cold, sleeps = sse_retry_pool(wire)
    async with borrowed:
        with pytest.raises(InfrastructureError, match=r"^tester-provider-failed$"):
            await next_message(
                provider,
                "采购",
                [],
                [],
                client=borrowed,
                stream=True,
                allow_transport_retry=True,
                initial_format="json_object",
                observe_wire=rows.append,
            )
        assert not borrowed.is_closed
    if first_outcome == "repair":
        assert pools == [0, 0, 1] and bodies[0] != bodies[1] == bodies[2]
    else:
        assert pools == [0, 1, 2] and bodies[0] == bodies[1] != bodies[2]
    assert "ValidationError" in bodies[2]["messages"][-1]["content"]
    assert sleeps == [1.5] and len(cold) == (1 if first_outcome == "repair" else 2)
    assert all(client.is_closed for client in cold)
    assert len(rows) == 3 and all(set(row) == _WIRE_KEYS for row in rows)
    check_budget(live_budget, 3)


async def test_development_sse_repairs_successfully_on_fresh_pool_after_read_timeout(
    provider, live_budget, sse_retry_pool
):
    seen, bodies, rows = [], [], []
    invalid = _Segments([_event(_delta("invalid")), _STOP, _DONE])
    valid = _Segments([_event(_delta(_SIM_REPLY)), _STOP, _DONE])

    async def wire(pool, request):
        seen.append(pool)
        bodies.append(json.loads(request.content))
        check_budget(live_budget, len(bodies))
        if len(bodies) == 1:
            raise httpx.ReadTimeout("offline", request=request)
        if len(bodies) == 2:
            return httpx.Response(200, stream=invalid)
        assert invalid.closed and cold[0].is_closed
        return httpx.Response(200, stream=valid)

    borrowed, cold, sleeps = sse_retry_pool(wire)
    async with borrowed:
        turn = await next_message(
            provider,
            "采购",
            [],
            [],
            client=borrowed,
            stream=True,
            allow_transport_retry=True,
            initial_format="json_object",
            observe_wire=rows.append,
        )
        assert not borrowed.is_closed
    assert turn == SimTurn(action="reply", text="我想采购")
    assert seen == [0, 1, 2] and sleeps == [1.5]
    assert valid.closed and len(cold) == 2 and all(client.is_closed for client in cold)
    assert bodies[0] == bodies[1] != bodies[2]
    assert "ValidationError" in bodies[2]["messages"][-1]["content"]
    assert [(row["attempt"], row["http_status"], row["exc_type"]) for row in rows] == [
        (1, None, "ReadTimeout"),
        (2, 200, None),
        (3, 200, None),
    ]
    check_budget(live_budget, 3)


@pytest.mark.parametrize("outcome", ["cancel", "foreign-timeout", "incomplete", "http-error"])
async def test_development_sse_never_retries_nontransient_outcomes(
    provider, live_budget, sse_retry_pool, outcome
):
    async def wire(pool, request):
        assert pool == 0
        check_budget(live_budget, 1)
        if outcome == "cancel":
            raise asyncio.CancelledError
        if outcome == "foreign-timeout":
            raise TimeoutError("raised by transport, not the per-wire deadline")
        if outcome == "http-error":
            return httpx.Response(503)
        return httpx.Response(200, stream=_Segments([_event(_delta(_SIM_REPLY)), _STOP]))

    borrowed, cold, sleeps = sse_retry_pool(wire)
    async with borrowed:
        expected = asyncio.CancelledError if outcome == "cancel" else InfrastructureError
        with pytest.raises(expected):
            await next_message(
                provider,
                "采购",
                [],
                [],
                client=borrowed,
                stream=True,
                allow_transport_retry=True,
                initial_format="json_object",
            )
    assert not cold and not sleeps
    check_budget(live_budget, 1)


@pytest.mark.parametrize("formal", [True, False])
async def test_no_dev_sse_phase_caps_without_its_retry_opt_in(
    provider, formal, request, sse_retry_pool
):
    ledger = request.getfixturevalue("budget" if formal else "live_budget")

    async def wire(pool, request):
        assert pool == 0
        check_budget(ledger, 1)
        assert request.extensions["timeout"] == dict.fromkeys(
            ("connect", "read", "write", "pool"), provider.timeout_s
        )
        raise httpx.ReadTimeout("offline")

    borrowed, cold, sleeps = sse_retry_pool(wire)
    async with borrowed:
        with pytest.raises(InfrastructureError, match=r"^tester-provider-failed$"):
            await next_message(
                provider,
                "采购",
                [],
                [],
                client=borrowed,
                stream=True,
                allow_transport_retry=formal,
            )
    assert not cold and not sleeps
    check_budget(ledger, 1)


@pytest.mark.parametrize("remaining", [Decimal(0), Decimal("0.008")])
async def test_development_sse_budget_denial_never_sends_or_observes_denied_wire(
    provider, live_budget, sse_retry_pool, remaining
):
    reserve_live_call(live_budget, MAX_USD - remaining, label="prep")
    rows, seen = [], []

    async def wire(pool, request):
        assert pool == 0
        seen.append(pool)
        raise httpx.ReadError("offline")

    borrowed, cold, sleeps = sse_retry_pool(wire)
    async with borrowed:
        with pytest.raises(ApprovalError, match="live_budget_exhausted") as caught:
            await next_message(
                provider,
                "采购",
                [],
                [],
                client=borrowed,
                stream=True,
                allow_transport_retry=True,
                initial_format="json_object",
                observe_wire=rows.append,
            )
        assert not borrowed.is_closed
    expected = int(remaining > 0)
    assert classify_failure(caught.value) == "infra_error"
    assert len(rows) == len(seen) == expected
    assert len(sleeps) <= expected and all(client.is_closed for client in cold)
    assert read_live_budget(live_budget)["calls"] == 1 + expected


def summary_case(case, attempts):
    return {**attempts[-1], "case": case, "attempts": attempts}


def summary_attempt(attribution):
    return dict(
        attempt=1,
        attribution=attribution,
        status=trial_status(attribution),
        failure=None,
        backend_state_ok=None,
        ui_parity_ok=None,
    )


@pytest.mark.parametrize(
    "final_attribution", [None, "simulator_error", "sut_failure", "infra_error"]
)
async def test_invalid_trials_can_be_retried_once(final_attribution):
    seen = []

    async def evaluate(number):
        seen.append(number)
        return summary_attempt("simulator_error" if number == 1 else final_attribution)

    attempts = await retry_invalid_trial(evaluate)
    assert seen == [1, 2]
    assert attempts[0]["status"] == "INVALID_TRIAL"
    assert attempts[-1] == summary_attempt(final_attribution)


@pytest.mark.parametrize("attribution", [None, "sut_failure", "infra_error"])
async def test_other_attributions_are_not_retried(attribution):
    async def evaluate(number):
        assert number == 1
        return summary_attempt(attribution)

    assert await retry_invalid_trial(evaluate) == [summary_attempt(attribution)]


def test_batch_gate_and_pass_k_only_include_valid_trials():
    assert classify_failure(SimulatorError("invalid")) == "simulator_error"
    assert classify_failure(AssertionError("product")) == "sut_failure"
    assert classify_failure(AssertionError("startup"), service_start=True) == "infra_error"
    passed, invalid, failed, infra = map(
        summary_attempt, (None, "simulator_error", "sut_failure", "infra_error")
    )
    cases = [summary_case("retry", [invalid, passed])]
    cases.extend(summary_case(str(n), [passed]) for n in range(18))
    assert batch_assessment(cases[:-1], complete=True)["verdict"] == "EVAL_HARNESS_BROKEN"
    boundary = batch_assessment(cases, complete=True)
    assert boundary["verdict"] == "passed" and boundary["invalid_trial_ratio"] == 0.05
    assert boundary["pass_k"] == {"1": 1}
    product = batch_assessment([*cases, summary_case("bad", [failed])], complete=True)
    assert product["verdict"] == "sut_failure" and product["pass_k"] == {"1": 0.95}
    environment = batch_assessment([*cases, summary_case("env", [infra])], complete=True)
    assert environment["verdict"] == "infra_error" and environment["pass_k"] == {"1": 1}
    assert batch_assessment(cases, complete=False)["verdict"] == "infra_error"


@pytest.mark.parametrize("tamper", [{"extra": "unsafe"}, {"failure": "sk-proj-0123456789abcdef"}])
def test_assessment_evidence_rejects_extra_keys_and_credentials(tmp_path, tamper):
    case = summary_case("H03", [summary_attempt(None)])
    case_path = tmp_path / "H03-assessment.json"
    write(case_path, case, CASE_ASSESSMENT_SCHEMA)
    assert json.loads(case_path.read_bytes()) == case

    batch_path = tmp_path / "assessment.json"
    finalize_batch(batch_path, [case], expected_ids=["H03"])
    batch = json.loads(batch_path.read_bytes())
    assert batch["cases"] == [case] and batch["pass_k"] == [{"k": 1, "rate": "1.0"}]

    rejected = tmp_path / "rejected.json"
    message = "Evidence keys differ" if "extra" in tamper else "Non-whitelisted evidence value"
    for schema, payload in (
        (CASE_ASSESSMENT_SCHEMA, {**case, **tamper}),
        (BATCH_ASSESSMENT_SCHEMA, {**batch, "cases": [{**case, **tamper}]}),
    ):
        with pytest.raises(AssertionError, match=message):
            write(rejected, payload, schema)
    assert not rejected.exists()


def test_formal_soft_failure_leaves_exit_code_to_the_formal_threshold(tmp_path):
    runner_report = price_report()
    case = summary_case(
        runner_report["case"],
        [{**summary_attempt("sut_failure"), "failure": runner_report["failure"]}],
    )
    case_path = tmp_path / "assessment.json"
    enforce_case_verdict(case, runner_report, formal=True)
    finalize_batch(case_path, [case], expected_ids=["H03"])
    assert json.loads(case_path.read_bytes())["verdict"] == "sut_failure"

    statuses = dict.fromkeys(planned_ids("formal-v5", "model-enabled", []), "passed")
    statuses["H03"] = "soft-failure"
    retained = FORMAL_IDS["formal-v5"]
    assert (
        resolve_formal(
            statuses, unchanged=True, exit_code=pytest.ExitCode.OK, retained_ids=retained
        )["verdict"]
        == "passed"
    )
    assert (
        resolve_formal(
            statuses, unchanged=True, exit_code=pytest.ExitCode.TESTS_FAILED, retained_ids=retained
        )["verdict"]
        == "inconclusive"
    )

    with pytest.raises(pytest.fail.Exception, match="sut_failure"):
        enforce_case_verdict(case, runner_report, formal=False)
    with pytest.raises(pytest.fail.Exception, match="sut_failure"):
        enforce_case_verdict(case, {**runner_report, "failure": "unexpected-draft"}, formal=True)
    for attribution in ("simulator_error", "infra_error"):
        assessment = summary_attempt(attribution)
        with pytest.raises(pytest.fail.Exception, match=attribution):
            enforce_case_verdict(assessment, runner_report, formal=True)


def test_harness_broken_blocks_after_writing_validated_batch_evidence(tmp_path):
    invalid = {**summary_attempt("simulator_error"), "failure": "tester-invalid-format"}
    passed = {**summary_attempt(None), "attempt": 2}
    retried = summary_case("H03", [invalid, passed])
    path = tmp_path / "assessment.json"
    with pytest.raises(pytest.fail.Exception, match=r"^EVAL_HARNESS_BROKEN$"):
        finalize_batch(path, [retried], expected_ids=["H03"])
    report = json.loads(path.read_bytes())
    assert report["verdict"] == "EVAL_HARNESS_BROKEN" and report["invalid_trial_ratio"] == "0.5"
    assert report["cases"] == [retried]


@pytest.mark.parametrize("backend", ["workspace", "requirement"])
def test_exact_backend_state_grades_independently_of_ui_and_prompt(backend):
    expected = ("ci-seat", 2, ["emp", "hr"], "构建验证")
    line = dict(item="ci-seat", quantity=2, people=["emp", "hr"])
    exact = dict(purpose_sha256=digest("构建验证"), lines=[line])
    wrong = dict(exact, lines=[line, line])
    turn = dict(workspace=None, requirement=None, ui=wrong, prompts=[])
    turn[backend] = exact
    assert score_draft(turn, expected, Runner.matches) == dict(
        backend_state_ok=True, ui_parity_ok=False
    )
    turn[backend], turn["ui"] = wrong, exact
    assert score_draft(turn, expected, Runner.matches) == dict(
        backend_state_ok=False, ui_parity_ok=True
    )


def test_browser_only_filters_aborted_capabilities_requests():
    source = r"""
import { recordRequestFailure } from './scripts/procurement_conversation_acceptance_browser.mjs';
const caps = '/v1/workspace/capabilities';
const requests = [
  [caps, 'net::ERR_ABORTED'],
  [caps, 'net::ERR_CONNECTION_RESET'],
  ['/v1/assistant/procurement-intake', 'net::ERR_ABORTED'],
  [caps, null],
];
const calls = requests.map(([path, error]) => {
  const call = { path, status: 0 };
  recordRequestFailure(call, error);
  return call;
});
process.stdout.write(JSON.stringify(calls));
"""
    process = subprocess.run(
        ["node", "--input-type=module", "-e", source],
        cwd=ROOT,
        env={**operating_env(), "CASEFLOW_ACCEPTANCE_BROWSER": ""},
        text=True,
        check=True,
        capture_output=True,
        timeout=15,
    )
    calls = json.loads(process.stdout)
    expected, *unexpected = calls
    assert expected["aborted"] is True and expected["error"] == "net::ERR_ABORTED"
    assert browser_api_calls(calls) == unexpected
    assert [call["error"] for call in unexpected] == [
        "net::ERR_CONNECTION_RESET",
        "net::ERR_ABORTED",
        None,
    ]
    assert browser_api_calls([{**expected, "status": 200}])
