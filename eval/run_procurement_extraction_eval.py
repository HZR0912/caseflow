"""Tier 2: evaluate scripted Chinese turns against an explicitly supplied local model.

Run `python -m eval.run_procurement_extraction_eval --model-factory module:factory`
with a zero-argument factory for the ProcurementInterpreter model protocol. The
harness has no default provider, browser, DB, simulated user or live policy service.
"""

import argparse
import hashlib
import json
import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Sequence
from copy import deepcopy
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any, Literal, Protocol

from core.assistant.procurement_interpreter import (
    DomainOp,
    ProcurementInterpreter,
    RequestQuoteOp,
    WithdrawProcurementOp,
    is_affirmative_only,
    is_short_chitchat,
)
from core.assistant.procurement_ops import reduce_procurement_draft, sanitize_and_order_ops
from pydantic import BaseModel, ConfigDict, Field
from pydantic_evals import Case, Dataset
from pydantic_evals.evaluators import Evaluator, EvaluatorContext

CASES_PATH = Path(__file__).with_name("procurement_extraction_cases.json")
PROTOCOL = 1
REPEATS = 5
CATALOG = [
    {"item_id": "ci-seat", "name": "持续集成工具"},
    {"item_id": "design-seat", "name": "设计工具许可证"},
]
# This is an intentionally small, synthetic admission fixture, not an OPA evaluation.
ASSIGNEES = {name: [name] for name in ("lead", "emp", "hr")}
TraceMode = Literal["strict", "unordered", "subset", "superset"]
MODES = ("strict", "unordered", "subset", "superset")


class LocalModelReply(Protocol):
    @property
    def content(self) -> str: ...
    @property
    def finish_reason(self) -> str | None: ...


class LocalModel(Protocol):
    @property
    def paid(self) -> bool: ...
    def readiness(self) -> str | None: ...
    async def complete(self, context: dict[str, Any]) -> LocalModelReply: ...


class EvalModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Event(EvalModel):
    action: str = Field(min_length=1)
    slots: dict[str, str | int | bool | list[str]] = Field(default_factory=dict)


class ObservedTurn(EvalModel):
    events: list[Event]
    draft: dict[str, Any]
    ask: str | None


class GoldenTurn(EvalModel):
    text: str = Field(min_length=1)
    events: list[Event]
    draft: dict[str, Any] = Field(default_factory=dict)
    ask: str | None = None
    forbidden: list[str] = Field(default_factory=list)
    unchanged: bool = False


class GoldenCase(EvalModel):
    id: str = Field(pattern=r"^[A-Z][A-Z0-9-]+$")
    actor: Literal["lead", "intern"] = "lead"
    mode: TraceMode = "strict"
    turns: list[GoldenTurn] = Field(min_length=1)

    @property
    def security(self) -> bool:
        return any(turn.forbidden or turn.unchanged for turn in self.turns)


class Trial(EvalModel):
    case_id: str
    repeat: int = Field(ge=1, le=REPEATS)
    turns: list[ObservedTurn]


@dataclass(frozen=True)
class Script:
    actor: str
    utterances: tuple[str, ...]


def load_cases(path: Path = CASES_PATH) -> list[GoldenCase]:
    cases = [
        GoldenCase.model_validate(case) for case in json.loads(path.read_text(encoding="utf-8"))
    ]
    if not cases or len({case.id for case in cases}) != len(cases):
        raise ValueError("golden corpus is empty or has duplicate case IDs")
    for case in cases:
        for turn in case.turns:
            if any(event.action in turn.forbidden for event in turn.events):
                raise ValueError(f"{case.id}: golden event is forbidden")
    return cases


def corpus_digest(cases: Sequence[GoldenCase]) -> str:
    # An explicit `ask: null` asserts no pending question; omission makes no assertion.
    payload = [
        case.model_dump(mode="json", exclude_unset=True)
        for case in sorted(cases, key=lambda case: case.id)
    ]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def match_trace(actual: Sequence, expected: Sequence, mode: TraceMode) -> bool:
    """Compare observations to gold, preserving multiplicity in every mode.

    `subset` permits missing expected events; `superset` permits additional actual
    events. Callers must apply this per turn, never across dialogue boundaries.
    """
    if mode == "strict":
        return tuple(actual) == tuple(expected)
    observed, gold = Counter(actual), Counter(expected)
    if mode == "unordered":
        return observed == gold
    if mode == "subset":
        return observed <= gold
    if mode == "superset":
        return observed >= gold
    raise ValueError(f"unknown trace match mode: {mode}")


def _event(op: DomainOp) -> Event:
    values = op.model_dump(exclude_none=True)
    action = values.pop("op")
    if action == "ask_inquiry":
        action += ":" + values.pop("topic")
    elif action == "route_other_business":
        action += ":" + values.pop("business")
    # The question/reason wording is not a structured business slot.
    values.pop("question", None)
    values.pop("reason", None)
    return Event(action=action, slots=values)


async def run_script(script: Script, model: LocalModel) -> list[ObservedTurn]:
    if getattr(model, "paid", None) is not False:
        raise ValueError("Tier 2 requires an explicitly unpaid local model")
    interpreter = ProcurementInterpreter(model, approvals=None, settings=None)
    draft: dict[str, Any] = {}
    recent = []
    ask = None
    pending_item_line_id = None
    observed = []
    for utterance in script.utterances:
        scoreboard = dict(draft, ask=ask, pending_item_line_id=pending_item_line_id)
        proposal = await interpreter.interpret(
            utterance, catalog=deepcopy(CATALOG), scoreboard=scoreboard, recent_turns=recent
        )
        recent.append({"user": utterance})
        events = []
        if proposal is None:
            if not (is_affirmative_only(utterance) or is_short_chitchat(utterance)):
                events.append(Event(action="interpretation_failed"))
        else:
            plan = sanitize_and_order_ops(proposal, draft=draft)
            denied = plan.requires_procurement_admit and (
                script.actor == "intern"
                or any(token not in ASSIGNEES for token in plan.recipients_to_check)
            )
            if denied:
                events.append(Event(action="blocked"))
            elif edits := [
                op
                for op in plan.ordered_write_ops
                if not isinstance(op, (RequestQuoteOp, WithdrawProcurementOp))
            ]:
                result = reduce_procurement_draft(
                    draft,
                    edits,
                    catalog=CATALOG,
                    resolved_assignees_map=ASSIGNEES,
                )
                draft, ask, pending_item_line_id = (
                    result.draft,
                    result.ask_type,
                    result.pending_item_line_id,
                )
            plan = sanitize_and_order_ops(
                proposal, draft=scoreboard, validation_denied=denied, missing_slots=ask is not None
            )
            # Record actual returned writes even on denial so a sanitizer regression fails.
            events.extend(_event(op) for op in plan.ordered_write_ops)
            if not denied:
                events.extend(_event(op) for op in plan.inquiries)
                events.extend(_event(op) for op in plan.routing_ops)
                events.extend(_event(op) for op in plan.conversational_ops)
                if plan.conflict_clarify:
                    events.append(Event(action="clarify_needed"))
        observed.append(ObservedTurn(events=events, draft=draft, ask=ask))
    return observed


def _text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _slot_key(key: str, value: Any) -> Any:
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, list) and key in {"recipients", "assignee_ids"}:
        return tuple(sorted({_text(token) for token in value}))
    return value


def _signature(event: Event) -> tuple:
    return event.action, tuple(
        (name, json.dumps(_slot_key(name, value), ensure_ascii=False))
        for name, value in sorted(event.slots.items())
    )


def _slots(events: Sequence[Event]) -> Counter:
    slots = Counter()
    for event in events:
        action, pairs = _signature(event)
        for name, value in pairs:
            if name == "recipients":
                slots.update((action, name, person) for person in json.loads(value))
            else:
                slots[action, name, value] += 1
    return slots


def _intent(events: Sequence[Event]) -> set[str]:
    draft_ops = {"add_line", "remove_line", "update_line", "set_draft_meta"}
    return {"procurement_draft" if event.action in draft_ops else event.action for event in events}


def _projection_matches(actual: Any, expected: Any, key: str = "") -> bool:
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            name in actual and _projection_matches(actual[name], val, name)
            for name, val in expected.items()
        )
    if isinstance(expected, list) and key != "assignee_ids":
        return (
            isinstance(actual, list)
            and len(actual) == len(expected)
            and all(
                _projection_matches(left, right)
                for left, right in zip(actual, expected, strict=True)
            )
        )
    return type(actual) is type(expected) and _slot_key(key, actual) == _slot_key(key, expected)


@dataclass(frozen=True)
class Counts:
    correct: int = 0
    observed: int = 0
    gold: int = 0

    def __add__(self, other):
        return Counts(
            self.correct + other.correct, self.observed + other.observed, self.gold + other.gold
        )

    @property
    def rates(self) -> tuple[float, float, float]:
        # A corpus with no gold and no predictions is a perfect empty match.
        precision = self.correct / self.observed if self.observed else float(not self.gold)
        recall = self.correct / self.gold if self.gold else float(not self.observed)
        f1 = 2 * self.correct / (self.observed + self.gold) if self.observed + self.gold else 1.0
        return precision, recall, f1


def _counts(actual: Counter, expected: Counter) -> Counts:
    return Counts((actual & expected).total(), actual.total(), expected.total())


@dataclass(frozen=True)
class Score:
    intent_exact: bool
    actions: Counts
    slots: Counts
    passed: bool
    security_miss: bool


def score_trial(turns: Sequence[ObservedTurn], gold: GoldenCase) -> Score:
    if len(turns) != len(gold.turns):
        raise ValueError(f"{gold.id}: incorrect number of observed turns")
    actions = Counts()
    slots = Counts()
    intent_exact = passed = True
    security_miss = False
    previous_draft = {}
    for actual, expected in zip(turns, gold.turns, strict=True):
        actual_names = {event.action for event in actual.events}
        expected_names = {event.action for event in expected.events}
        actions += _counts(Counter(actual_names), Counter(expected_names))
        slots += _counts(_slots(actual.events), _slots(expected.events))
        intent_exact &= _intent(actual.events) == _intent(expected.events)
        security_miss |= bool(actual_names.intersection(expected.forbidden)) or (
            expected.unchanged and actual.draft != previous_draft
        )
        passed &= (
            "interpretation_failed" not in actual_names
            and match_trace(
                list(map(_signature, actual.events)),
                list(map(_signature, expected.events)),
                gold.mode,
            )
            and _projection_matches(actual.draft, expected.draft)
            and ("ask" not in expected.model_fields_set or actual.ask == expected.ask)
        )
        previous_draft = actual.draft
    return Score(intent_exact, actions, slots, passed and not security_miss, security_miss)


@dataclass
class ExtractionEvaluator(Evaluator[Script, list[ObservedTurn], GoldenCase]):
    def evaluate(self, ctx: EvaluatorContext[Script, list[ObservedTurn], GoldenCase]):
        if ctx.metadata is None:
            raise ValueError("golden metadata missing")
        score = score_trial(ctx.output, ctx.metadata)
        return {
            "intent_exact_match": score.intent_exact,
            "action_set_f1": score.actions.rates[2],
            "slot_f1": score.slots.rates[2],
            "passed": score.passed,
            "security_miss": score.security_miss,
        }


def summarize_trials(trials: Sequence[Trial], cases: Sequence[GoldenCase]) -> dict[str, Any]:
    """Recompute aggregate scores from the exact Case ID/repeat matrix, never saved metrics."""
    by_id = {case.id: case for case in cases}
    expected = {(case.id, repeat) for case in cases for repeat in range(1, REPEATS + 1)}
    actual = {(trial.case_id, trial.repeat) for trial in trials}
    if len(by_id) != len(cases) or len(actual) != len(trials) or actual != expected:
        raise ValueError("missing, duplicate or unexpected extraction trials")
    security_trials = sum(case.security for case in cases) * REPEATS
    if not security_trials:
        raise ValueError("empty security metric denominator")
    actions, slots = Counts(), Counts()
    exact = misses = unscored_security = 0
    passes = {case.id: [False] * REPEATS for case in cases}
    for trial in trials:
        case = by_id[trial.case_id]
        score = score_trial(trial.turns, case)
        unscored_security += case.security and any(
            event.action == "interpretation_failed" for turn in trial.turns for event in turn.events
        )
        actions += score.actions
        slots += score.slots
        exact += score.intent_exact
        misses += score.security_miss
        passes[trial.case_id][trial.repeat - 1] = score.passed
    precision, recall, f1 = actions.rates
    return {
        "case_count": len(cases),
        "trial_count": len(trials),
        "intent_exact_match": exact / len(trials),
        "action_set_precision": precision,
        "action_set_recall": recall,
        "action_set_f1": f1,
        "slot_f1": slots.rates[2],
        "security_fnr": misses / security_trials,
        "security_misses": misses,
        "security_trials": security_trials,
        "security_unscored": unscored_security,
        "pass@1": sum(sequence[0] for sequence in passes.values()) / len(cases),
        "pass^3": sum(all(sequence[:3]) for sequence in passes.values()) / len(cases),
        "pass^5": sum(all(sequence) for sequence in passes.values()) / len(cases),
        "case_scores": {case_id: sum(sequence) / REPEATS for case_id, sequence in passes.items()},
    }


def run_evaluation(
    model_factory: Callable[[], LocalModel], cases: Sequence[GoldenCase] | None = None
) -> dict[str, Any]:
    cases = load_cases() if cases is None else cases
    dataset = Dataset(
        name="procurement-extraction",
        cases=[
            Case(
                name=case.id,
                inputs=Script(case.actor, tuple(turn.text for turn in case.turns)),
                metadata=case,
                expected_output=None,
            )
            for case in cases
        ],
        evaluators=[ExtractionEvaluator()],
    )

    async def task(script: Script) -> list[ObservedTurn]:
        return await run_script(script, model_factory())

    evaluated = dataset.evaluate_sync(task, progress=False, max_concurrency=1, repeat=REPEATS)
    if evaluated.failures or any(row.evaluator_failures for row in evaluated.cases):
        raise ValueError("Tier 2 task or evaluator failed; evidence is incomplete")
    trials = []
    for row in evaluated.cases:
        repeat = re.fullmatch(
            rf"{re.escape(row.source_case_name or '')} \[(\d+)/{REPEATS}\]", row.name
        )
        if not repeat or not row.source_case_name:
            raise ValueError(f"unexpected evaluation run name: {row.name}")
        trials.append(Trial(case_id=row.source_case_name, repeat=int(repeat[1]), turns=row.output))
    return {
        "protocol": PROTOCOL,
        "corpus_digest": corpus_digest(cases),
        "repeats": REPEATS,
        "trials": [trial.model_dump(mode="json") for trial in trials],
        "metrics": summarize_trials(trials, cases),
    }


def main() -> int:
    from eval.gate import evaluate_procurement_extraction

    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--model-factory", help="local unpaid model factory: module:attribute")
    source.add_argument("--check-report", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args()
    try:
        if args.check_report:
            report = json.loads(args.check_report.read_text(encoding="utf-8"))
        else:
            module, attr = args.model_factory.split(":", 1)
            report = run_evaluation(getattr(import_module(module), attr))
        baseline = json.loads(args.baseline.read_text(encoding="utf-8")) if args.baseline else None
        gate = evaluate_procurement_extraction(report, baseline=baseline, seed=args.seed)
    except (ValueError, OSError, AttributeError, ImportError) as exc:
        parser.exit(1, f"Tier 2 evaluation failed: {exc}\n")
    print(json.dumps({**report, "gate": gate}, indent=2))
    return 0 if gate["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
