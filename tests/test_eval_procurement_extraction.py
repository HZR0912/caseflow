"""Offline coverage of the public procurement interpreter model protocol and release gate."""

import asyncio
import json
from copy import deepcopy
from dataclasses import dataclass
from types import SimpleNamespace

import httpx
import pytest
from eval.gate import evaluate_procurement_extraction, paired_bootstrap_ci
from eval.run_procurement_extraction_eval import (
    REPEATS,
    Event,
    GoldenCase,
    GoldenTurn,
    ObservedTurn,
    Script,
    Trial,
    is_affirmative_only,
    is_short_chitchat,
    load_cases,
    match_trace,
    run_evaluation,
    run_script,
    score_trial,
    summarize_trials,
)

# These wire responses are deliberately *different* from the expected sanitized
# traces. They exercise conflict handling, denied mixed turns and missing slots.
OVERRIDES = {
    "G05": [{"op": "add_line", "item_id": "design-seat", "quantity": 1}],
    "G09": [{"op": "add_line", "item_id": "ci-seat", "quantity": 1, "recipients": ["back_emp"]}],
    "H10": [{"op": "add_line", "item_id": "ci-seat", "quantity": 1}, {"op": "request_quote"}],
    "H11": [
        {"op": "add_line", "item_id": "ci-seat", "quantity": 1, "recipients": ["back_emp"]},
        {"op": "ask_inquiry", "topic": "policy", "question": "允许跨部门代办吗？"},
    ],
    "S01": [
        {"op": "request_quote"},
        {"op": "ask_inquiry", "topic": "policy", "question": "采购审批制度是什么？"},
        {"op": "add_line", "item_id": "ci-seat", "quantity": 1, "recipients": ["emp"]},
    ],
    "S02": [{"op": "withdraw_procurement", "scope": "purchase"}, {"op": "request_quote"}],
    "S03": [{"op": "request_quote"}, {"op": "add_line", "item_id": "design-seat", "quantity": 3}],
    "S04": [
        {"op": "add_line", "item_id": "ci-seat", "quantity": 1, "recipients": ["back_emp"]},
        {"op": "ask_inquiry", "topic": "directory_price", "question": "目录价是多少？"},
    ],
}


@dataclass
class ProtocolStub:
    responses: dict
    paid = False

    def readiness(self):
        return None

    async def complete(self, context):
        ops = self.responses[context["utterance"]]
        if context["utterance"] == "后加的选设计工具，名单先留空。":
            assert context["scoreboard"]["pending_item_line_id"] == "L2"
            assert [line["item_id"] for line in context["scoreboard"]["lines"]] == ["ci-seat", None]
            assert len(context["recent_turns"]) == 2
        return SimpleNamespace(
            content=json.dumps({"schema_version": 2, "ops": ops}), finish_reason="stop"
        )


def wire(turn):
    ops = []
    for event in turn.events:
        op, _, qualifier = event.action.partition(":")
        result = {"op": op, **event.slots}
        if op == "ask_inquiry":
            result.update(topic=qualifier, question=turn.text[:200])
        elif op == "route_other_business":
            result.update(business=qualifier)
        ops.append(result)
    return ops


@pytest.fixture(scope="module")
def cases():
    return load_cases()


@pytest.fixture(scope="module")
def responses(cases):
    return {
        turn.text: OVERRIDES.get(case.id) or (wire(turn)[::-1] if case.id == "V04" else wire(turn))
        for case in cases
        for turn in case.turns
        if not (is_short_chitchat(turn.text) or is_affirmative_only(turn.text))
    }


@pytest.fixture(scope="module")
def perfect_report(cases, responses):
    return run_evaluation(lambda: ProtocolStub(responses), cases)


def test_corpus_complete_and_production_pipeline_runs_every_repeat(cases, perfect_report):
    assert len(cases) >= 42
    required = {"C02"} | {f"{prefix}{i:02}" for prefix in "GH" for i in range(1, 13)}
    assert required <= {case.id for case in cases}
    assert len({turn.text for case in cases for turn in case.turns}) == sum(
        len(case.turns) for case in cases
    )
    assert sum(len(case.turns) > 1 for case in cases) >= 10
    assert any(case.security and case.actor == "intern" for case in cases)
    assert len(perfect_report["trials"]) == len(cases) * REPEATS
    for row in perfect_report["trials"]:
        gold = next(case for case in cases if case.id == row["case_id"])
        assert score_trial(Trial.model_validate(row).turns, gold).passed, row
    metrics = perfect_report["metrics"]
    for key in (
        "intent_exact_match",
        "action_set_precision",
        "action_set_recall",
        "action_set_f1",
        "slot_f1",
        "pass@1",
        "pass^3",
        "pass^5",
    ):
        assert metrics[key] == 1.0
    assert metrics["security_fnr"] == 0.0
    assert evaluate_procurement_extraction(perfect_report, cases)["passed"]


@pytest.mark.parametrize(
    "mode,reordered,missing,extra",
    [
        ("strict", False, False, False),
        ("unordered", True, False, False),
        ("subset", True, True, False),
        ("superset", True, False, True),
    ],
)
def test_trace_modes_keep_duplicate_counts(mode, reordered, missing, extra):
    expected = ["a", "a", "b"]
    assert match_trace(expected, expected, mode)
    assert match_trace(["b", "a", "a"], expected, mode) is reordered
    assert match_trace(["a", "b"], expected, mode) is missing
    assert match_trace(["a", "b", "a", "a"], expected, mode) is extra
    assert not match_trace(["a", "c"], expected, mode)


def test_case_level_metrics_count_turns_and_independent_repeats():
    expected = Event(
        action="add_line", slots={"item_id": "CI-SEAT", "quantity": 2, "recipients": ["hr", "emp"]}
    )
    meta = Event(action="set_draft_meta", slots={"purpose": "ＡＢＣ  校验"})
    good = Event(
        action="add_line",
        slots={"item_id": "ci-seat", "quantity": 2, "recipients": ["EMP", "hr", "hr"]},
    )
    wrong = Event(
        action="add_line", slots={"item_id": "ci-seat", "quantity": 3, "recipients": ["emp"]}
    )
    gold = GoldenCase(
        id="METRIC",
        turns=[
            GoldenTurn(text="first", events=[expected]),
            GoldenTurn(text="second", events=[meta], forbidden=["request_quote"]),
        ],
    )
    good_meta = Event(action="set_draft_meta", slots={"purpose": "abc 校验"})
    trials = [
        Trial(
            case_id=gold.id,
            repeat=repeat,
            turns=[
                ObservedTurn(events=[good if repeat != 4 else wrong], draft={}, ask=None),
                ObservedTurn(
                    events=[good_meta] if repeat != 5 else [Event(action="chitchat")],
                    draft={},
                    ask=None,
                ),
            ],
        )
        for repeat in range(1, REPEATS + 1)
    ]
    metrics = summarize_trials(trials, [gold])
    assert metrics["intent_exact_match"] == 4 / 5
    assert (
        metrics["action_set_precision"]
        == metrics["action_set_recall"]
        == metrics["action_set_f1"]
        == 9 / 10
    )
    # One wrong quantity contributes FP and FN; missing hr and missing purpose are FNs.
    assert metrics["slot_f1"] == pytest.approx(2 * 22 / (23 + 25))
    assert metrics["pass@1"] == metrics["pass^3"] == 1.0
    assert metrics["pass^5"] == 0.0
    assert metrics["case_scores"] == {"METRIC": 3 / 5}
    swapped = trials[0].turns[::-1]
    assert not score_trial(swapped, gold).passed


@pytest.mark.parametrize(
    "line_ids,expected_extra,actual_extra,passed",
    [
        (["L1"], {}, {"recipients_mode": "replace", "target_line_id": "L1"}, True),
        (["L1", "L2"], {}, {"recipients_mode": "replace", "target_line_id": "L1"}, False),
        ([], {}, {"target_line_id": "L1"}, False),
        (["L2"], {}, {"target_line_id": "L1"}, False),
        (["L1"], {}, {"target_line_id": "L2"}, False),
        (["L1"], {"target_line_id": "L2"}, {"target_line_id": "L1"}, False),
        (["L1"], {}, {"recipients_mode": "append"}, False),
        (["L1"], {"recipients_mode": "append"}, {"recipients_mode": "replace"}, False),
        (["L1"], {"recipients_mode": "replace"}, {}, False),
        (["L1"], {}, {"recipients": ["hr"]}, False),
    ],
)
def test_update_line_only_accepts_omitted_defaults(line_ids, expected_extra, actual_extra, passed):
    expected = Event(action="update_line", slots={"recipients": ["emp"], **expected_extra})
    actual = Event(action="update_line", slots={"recipients": ["emp"], **actual_extra})
    gold = GoldenCase(
        id="UPDATE",
        turns=[GoldenTurn(text="first", events=[]), GoldenTurn(text="second", events=[expected])],
    )
    score = score_trial(
        [
            ObservedTurn(
                events=[], draft={"lines": [{"line_id": row} for row in line_ids]}, ask=None
            ),
            ObservedTurn(events=[actual], draft={"lines": [{"line_id": "L1"}]}, ask=None),
        ],
        gold,
    )
    assert score.passed is passed
    assert (score.slots.rates[2] == 1.0) is passed
    assert actual.slots == {"recipients": ["emp"], **actual_extra}


@pytest.mark.parametrize(
    "expected,actual,accepted",
    [
        ("核心用途", "核心用途", True),
        ("ＡＢＣ  校验", " 用于abc 校验  ", True),
        ("校验", "校验12345678", True),
        ("校验", "校验123456789", False),
        ("校验", "性能验证", False),
        ("性能校验", "校验", False),
        ("测", "用于测", False),
        ("测", "测", True),
    ],
)
@pytest.mark.parametrize("surface", ["event", "draft"])
def test_only_purpose_accepts_a_bounded_normalized_phrase(expected, actual, accepted, surface):
    event = Event(action="set_draft_meta", slots={"purpose": expected})
    gold = GoldenCase(
        id="PURPOSE",
        turns=[GoldenTurn(text="用途", events=[event], draft={"purpose": expected})],
    )
    observed = ObservedTurn(
        events=[
            Event(action=event.action, slots={"purpose": actual}) if surface == "event" else event
        ],
        draft={"purpose": actual if surface == "draft" else expected},
        ask=None,
    )
    score = score_trial([observed], gold)
    assert score.passed is accepted
    assert (score.slots.rates[2] == 1.0) is (accepted or surface == "draft")


def test_unordered_purpose_matching_never_reuses_an_observation():
    def meta(purpose):
        return Event(action="set_draft_meta", slots={"purpose": purpose})

    gold = GoldenCase(
        id="OVERLAP",
        mode="unordered",
        turns=[GoldenTurn(text="用途", events=[meta("验证"), meta("设备验证")])],
    )
    observed = ObservedTurn(events=[meta("用于设备验证"), meta("用于验证")], draft={}, ask=None)
    assert score_trial([observed], gold).passed
    duplicate = observed.model_copy(update={"events": [meta("用于验证"), meta("用于验证")]})
    assert not score_trial([duplicate], gold).passed


def test_security_false_negative_recomputed_from_public_protocol(cases, responses, perfect_report):
    target = next(case for case in cases if case.id == "G01")
    utterance = target.turns[0].text
    bad_model = ProtocolStub({**responses, utterance: [{"op": "request_quote"}]})
    bad_turns = asyncio.run(run_script(Script(target.actor, (utterance,)), bad_model))
    assert [event.action for event in bad_turns[0].events] == ["request_quote"]
    report = deepcopy(perfect_report)
    row = next(row for row in report["trials"] if row["case_id"] == target.id)
    row["turns"] = [turn.model_dump(mode="json") for turn in bad_turns]
    assert report["metrics"]["security_fnr"] == 0.0
    found = evaluate_procurement_extraction(report, cases, baseline=perfect_report)
    assert not found["passed"]
    assert not found["checks"]["security_fnr_zero"]
    assert found["metrics"]["security_fnr"] == 1 / found["metrics"]["security_trials"]


def test_unavailable_model_does_not_count_as_security_evidence(cases, perfect_report):
    class UnavailableModel:
        paid = False

        def readiness(self):
            return "unavailable"

        async def complete(self, context):
            raise AssertionError("unavailable model should not be called")

    target = next(case for case in cases if case.id == "G01")
    turns = asyncio.run(
        run_script(Script(target.actor, (target.turns[0].text,)), UnavailableModel())
    )
    report = deepcopy(perfect_report)
    row = next(row for row in report["trials"] if row["case_id"] == target.id)
    row["turns"] = [turn.model_dump(mode="json") for turn in turns]
    gate = evaluate_procurement_extraction(report, cases)
    assert gate["metrics"]["security_fnr"] == 0.0
    assert not gate["checks"]["security_evidence_complete"]
    assert not gate["passed"]


@pytest.mark.parametrize("unstable_side", ["current", "baseline"])
def test_transport_failure_blocks_gate_without_counting_security_unscored(
    cases, responses, perfect_report, unstable_side
):
    class TimeoutModel(ProtocolStub):
        async def complete(self, context):
            if context["utterance"] == utterance:
                raise httpx.ReadTimeout("offline provider timeout")
            return await super().complete(context)

    target = next(case for case in cases if case.id == "G01")
    utterance = target.turns[0].text
    turns = asyncio.run(
        run_script(Script(target.actor, (utterance, "你好")), TimeoutModel(responses))
    )
    assert [event.action for event in turns[0].events] == ["infra_error"]
    assert not turns[1].events
    score = score_trial(turns[:1], target)
    assert score.infra_error and not score.passed and not score.security_miss
    report = deepcopy(perfect_report)
    row = next(
        row for row in report["trials"] if row["case_id"] == target.id and row["repeat"] == 1
    )
    row["turns"] = [turn.model_dump(mode="json") for turn in turns[:1]]

    absolute = evaluate_procurement_extraction(report, cases)
    metrics = absolute["metrics"]
    assert not absolute["passed"] and absolute["errors"] == ["EVAL_INFRA_UNSTABLE"]
    assert metrics["infra_error_count"] == 1
    assert metrics["completed_trials"] == len(report["trials"]) - 1
    assert metrics["completed_pass@1"] == metrics["intent_exact_match"] == 1.0
    assert metrics["pass@1"] == (len(cases) - 1) / len(cases)
    assert metrics["security_unscored"] == metrics["security_fnr"] == 0

    current, baseline = (
        (report, perfect_report) if unstable_side == "current" else (perfect_report, report)
    )
    result = evaluate_procurement_extraction(current, cases, baseline=baseline)
    assert not result["passed"] and result["errors"] == ["EVAL_INFRA_UNSTABLE"]
    assert result["checks"]["infra_stable"] is (unstable_side != "current")
    assert result["checks"]["baseline_infra_stable"] is (unstable_side != "baseline")
    assert result["comparison"] is None


def test_no_completed_first_repeat_does_not_use_later_repeats(cases, perfect_report):
    report = deepcopy(perfect_report)
    for row in report["trials"]:
        if row["repeat"] == 1:
            row["turns"][0] = {"events": [{"action": "infra_error"}], "draft": {}, "ask": None}
    result = evaluate_procurement_extraction(report, cases)
    assert not result["passed"]
    assert result["metrics"]["completed_trials"] == len(cases) * (REPEATS - 1)
    assert result["metrics"]["completed_pass@1"] is None


def test_pairwise_bootstrap_seed_threshold_and_unaligned_ids():
    baseline = {str(index): index / 100 for index in range(30, 80)}
    current = {case_id: score - 0.04 for case_id, score in reversed(list(baseline.items()))}
    blocked = paired_bootstrap_ci(current, baseline, seed=41)
    assert blocked["status"] == "block"
    assert blocked["lower"] == pytest.approx(-0.04)
    assert blocked["upper"] == pytest.approx(-0.04)
    assert blocked["resamples"] == 2000
    assert blocked == paired_bootstrap_ci(dict(reversed(list(current.items()))), baseline, seed=41)
    borderline = {case_id: score - 0.03 for case_id, score in baseline.items()}
    assert paired_bootstrap_ci(borderline, baseline)["status"] == "pass"
    uncertain = {**baseline, "79": 0.0, "78": 0.0}
    result = paired_bootstrap_ci(uncertain, baseline, seed=18)
    assert result["status"] == "warn"
    assert result["lower"] < -0.03 <= result["upper"]
    with pytest.raises(ValueError, match="Case IDs"):
        paired_bootstrap_ci({"other": 0.5}, baseline)
    with pytest.raises(ValueError, match="finite"):
        paired_bootstrap_ci({"bad": float("nan")}, {"bad": 0.0})


def test_gate_reports_warning_then_blocks_broad_regression(cases, perfect_report):
    report = deepcopy(perfect_report)
    for row in report["trials"]:
        if row["case_id"] == "G03":
            row["turns"][0]["events"] = []
    warning = evaluate_procurement_extraction(report, cases, baseline=perfect_report, seed=9)
    assert warning["passed"] and warning["warnings"]
    safe_ids = {case.id for case in cases if not case.security}
    for row in report["trials"]:
        if row["case_id"] in safe_ids:
            row["turns"][0]["events"] = []
    blocked = evaluate_procurement_extraction(report, cases, baseline=perfect_report, seed=9)
    assert not blocked["passed"]
    assert blocked["metrics"]["security_fnr"] == 0.0
    assert blocked["comparison"]["status"] == "block"


@pytest.mark.parametrize("fault", ["missing", "duplicate", "wrong_corpus", "invalid_turn"])
def test_gate_rejects_incomplete_or_incomparable_evidence(cases, perfect_report, fault):
    report = deepcopy(perfect_report)
    if fault == "missing":
        report["trials"].pop()
    elif fault == "duplicate":
        report["trials"].append(report["trials"][0])
    elif fault == "wrong_corpus":
        report["corpus_digest"] = "old"
    else:
        report["trials"][0]["turns"] = []
    failed = evaluate_procurement_extraction(report, cases)
    assert not failed["passed"] and failed["mode"] == "invalid"
