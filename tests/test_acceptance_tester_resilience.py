"""Zero-cost regression tests for the external acceptance simulator and scoring."""

import json
import subprocess
from decimal import Decimal

import httpx
import pytest
import respx
from apps.api.settings import PlanningProvider
from pydantic import ValidationError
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
    retry_invalid_trial,
    score_draft,
    trial_status,
)
from scripts.procurement_formal_budget import journal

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
    assert first["messages"] == second["messages"]
    assert "ValidationError" in third["messages"][-1]["content"]
    assert turn == SimTurn(action="stop_blocked")
    check_budget(budget, 3)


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
