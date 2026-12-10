"""Explicitly paid, resumable Tier 2 evaluation of the synthetic extraction corpus."""

import argparse
import asyncio
import json
import logging
import os
import tempfile
from contextlib import ExitStack
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from time import perf_counter

import httpx
from apps.api.settings import Settings
from core.assistant.model_diagnostics import ModelResponseError, response_metadata
from core.assistant.procurement_interpreter import (
    ProcurementInterpreter,
    ProcurementInterpreterModel,
)
from core.errors import ApprovalError
from eval.gate import evaluate_procurement_extraction
from eval.run_procurement_extraction_eval import (
    PROTOCOL,
    ObservedTurn,
    Script,
    Trial,
    _run_interpreter_script,
    corpus_digest,
    load_cases,
    score_trial,
    summarize_trials,
)
from scripts.model_smoke_budget import locked
from scripts.procurement_conversation_acceptance_evidence import SECRET
from scripts.procurement_v2_live_budget import DEFAULT_PATH, reserve_live_call

ROOT = Path(__file__).resolve().parents[1]
MODEL = "gpt-6.2-sol"
REPEAT_OPTIONS = (1, 3, 5)
MAX_INFRA = 2
OPS = {
    "add_line",
    "update_line",
    "remove_line",
    "set_draft_meta",
    "ask_inquiry",
    "request_quote",
    "withdraw_procurement",
    "route_other_business",
    "chitchat",
    "out_of_scope",
    "clarify_needed",
}
SLOT_FIELDS = {
    "item_id",
    "new_item_id",
    "quantity",
    "recipients",
    "recipients_mode",
    "target_line_id",
    "purpose",
    "budget_cents",
    "reuse_mode",
    "shortfall_policy",
    "topup_limit",
    "scope",
    "topic",
    "business",
    "question",
    "reason",
}


class LiveStop(RuntimeError):
    """Stop the run without allowing an interpreter fallback to make another request."""


def redact(value, secret):
    if isinstance(value, str):
        return "[redacted]" if SECRET.search(value) or (secret and secret in value) else value
    if isinstance(value, list):
        return [redact(item, secret) for item in value]
    if isinstance(value, dict):
        return {redact(key, secret): redact(item, secret) for key, item in value.items()}
    return value


def reply_summary(reply):
    metadata = response_metadata(reply.content, reply.finish_reason, reply.response_bytes)
    try:
        value = json.loads(reply.content)
    except ValueError:
        return {**metadata, "shape": "non-json"}
    ops = value.get("ops") if isinstance(value, dict) else None
    if not isinstance(ops, list):
        return {**metadata, "shape": "missing-ops"}
    return {
        **metadata,
        "shape": "ops",
        "ops_count": len(ops),
        "ops": [
            {
                "op": op["op"] if isinstance(op.get("op"), str) and op["op"] in OPS else "unknown",
                "fields": sorted(SLOT_FIELDS.intersection(op)),
            }
            if isinstance(op, dict)
            else {"op": "invalid", "fields": []}
            for op in ops[:12]
        ],
    }


class MeteredModel(ProcurementInterpreterModel):
    def __init__(self, settings, client, ledger):
        super().__init__(settings, client=client)
        self.ledger = ledger
        self.attempts = []

    async def complete(self, context):
        try:
            reserve_live_call(
                self.ledger,
                max(Decimal("0.008"), self.reservation(context)),
                label="tier2-extraction",
            )
        except (ApprovalError, OSError) as exc:
            raise LiveStop("budget-reservation-failed") from exc
        started = perf_counter()
        evidence = {"response_format": context.get("_response_format", self.response_format)}
        self.attempts.append(evidence)
        try:
            reply = await super().complete(context)
        except httpx.HTTPStatusError as exc:
            evidence.update(error="http-status", http_status=exc.response.status_code)
            raise
        except (httpx.RequestError, asyncio.CancelledError) as exc:
            evidence.update(error=type(exc).__name__)
            raise
        except ModelResponseError as exc:
            evidence.update(error=exc.diagnostic["classification"])
            raise
        else:
            evidence.update(summary=reply_summary(reply))
            return reply
        finally:
            evidence["elapsed_ms"] = round((perf_counter() - started) * 1000, 1)

    def drain_attempts(self):
        attempts, self.attempts = self.attempts, []
        return attempts


def select_settings():
    providers = [
        p for p in Settings(_env_file=ROOT / ".env").planning_providers if p.model == MODEL
    ]
    if len(providers) != 1 or not providers[0].base_url.startswith("https://"):
        raise LiveStop("provider-selection-failed")
    # Only the local atomic ledger supplies cumulative authorization. The interpreter
    # still applies the product per-turn cap; its DB-dependent budget is not used here.
    return Settings(
        _env_file=None,
        planning_providers=providers,
        assistant_model_enabled=True,
        assistant_budget_unlimited=True,
        assistant_budget_id="",
        assistant_budget_usd=0,
    )


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as handle:
            temporary = Path(handle.name)
            json.dump(data, handle, ensure_ascii=False, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load_checkpoint(path, cases, repeats):
    if path is None:
        return [], []
    saved = json.loads(path.read_bytes())
    if (
        type(saved.get("protocol")) is not int
        or saved["protocol"] != PROTOCOL
        or saved.get("corpus_digest") != corpus_digest(cases)
        or saved.get("model") != MODEL
        or type(saved.get("repeats")) is not int
        or saved["repeats"] not in REPEAT_OPTIONS
        or saved["repeats"] > repeats
    ):
        raise LiveStop("checkpoint-identity-mismatch")
    by_id = {case.id: case for case in cases}
    trials = [Trial.model_validate(row) for row in saved["trials"]]
    transcripts = saved["transcripts"]
    if not isinstance(transcripts, list) or len(trials) != len(transcripts):
        raise LiveStop("checkpoint-invalid-transcripts")
    seen = set()
    for trial, trace in zip(trials, transcripts, strict=True):
        key = (trial.case_id, trial.repeat)
        if (
            key in seen
            or trial.case_id not in by_id
            or trial.repeat > saved["repeats"]
            or len(trial.turns) != len(by_id[trial.case_id].turns)
            or (trace["case_id"], trace["repeat"]) != key
            or len(trace["turns"]) != len(trial.turns)
        ):
            raise LiveStop("checkpoint-invalid-trial")
        seen.add(key)
    return trials, transcripts


async def run_live(
    cases,
    model,
    settings,
    *,
    repeats,
    output,
    resume_from=None,
    secret="",
    max_infra=2,
    retry_infra_errors=False,
):
    if repeats not in REPEAT_OPTIONS or not 1 <= max_infra <= MAX_INFRA:
        raise LiveStop("invalid-live-limit")
    if retry_infra_errors and (resume_from is None or output.resolve() == resume_from.resolve()):
        raise LiveStop("infra-retry-requires-distinct-archive")
    trials, transcripts = load_checkpoint(resume_from, cases, repeats)
    retry_pairs = set()
    recovery = None
    if resume_from is not None:
        recovery = json.loads(resume_from.read_bytes()).get("infra_recovery")
    if retry_infra_errors:
        by_id = {case.id: case for case in cases}
        retained = []
        for trial, trace in zip(trials, transcripts, strict=True):
            if score_trial(trial.turns, by_id[trial.case_id]).infra_error:
                retry_pairs.add((trial.case_id, trial.repeat))
            else:
                retained.append((trial, trace))
        if not retry_pairs:
            raise LiveStop("archive-has-no-infra-trials")
        if recovery is not None:
            raise LiveStop("archive-already-recovered")
        trials = [trial for trial, _ in retained]
        transcripts = [trace for _, trace in retained]
        recovery = {
            "archive": resume_from.name,
            "archive_sha256": sha256(resume_from.read_bytes()).hexdigest(),
            "retried_trials": [
                {"case_id": case_id, "repeat": repeat} for case_id, repeat in sorted(retry_pairs)
            ],
        }
    elif recovery is not None:
        retry_pairs = {(row["case_id"], row["repeat"]) for row in recovery["retried_trials"]}
    seen = {(trial.case_id, trial.repeat) for trial in trials}
    digest = corpus_digest(cases)
    streak = 0
    stop_reason = None
    partial = None

    def save():
        complete = len(trials) == len(cases) * repeats
        report = {
            "protocol": PROTOCOL,
            "corpus_digest": digest,
            "model": MODEL,
            "repeats": repeats,
            "status": "complete" if complete else "stopped" if stop_reason else "running",
            "stop_reason": stop_reason,
            "completed_trial_count": len(trials),
            "trials": [trial.model_dump(mode="json") for trial in trials],
            "transcripts": transcripts,
            "infra_recovery": recovery,
            "partial_trial": partial,
            "metrics": None,
            "gate": None,
        }
        if complete:
            report["metrics"] = summarize_trials(trials, cases, expected_repeats=repeats)
            report["gate"] = evaluate_procurement_extraction(
                report, cases, expected_repeats=repeats
            )
        atomic_write(output, redact(report, secret))
        return report

    if retry_infra_errors:
        save()
    for repeat in range(1, repeats + 1):
        for case in cases:
            if (case.id, repeat) in seen:
                continue
            retrying = (case.id, repeat) in retry_pairs
            trace = {"case_id": case.id, "repeat": repeat, "turns": []}
            script = Script(case.actor, tuple(turn.text for turn in case.turns))
            interpreter = ProcurementInterpreter(model, approvals=None, settings=settings)

            def on_turn(
                turn, error, *, trace=trace, total_turns=len(case.turns), retrying=retrying
            ):
                nonlocal streak, stop_reason
                attempts = model.drain_attempts()
                turn_data = redact(turn.model_dump(mode="json"), secret)
                trace["turns"].append({**turn_data, "error_kind": error, "attempts": attempts})
                if error == "infra":
                    streak += 1
                elif attempts:
                    streak = 0
                if retrying and error == "infra":
                    stop_reason = "infra-error-recurred-on-retry"
                elif streak >= max_infra:
                    stop_reason = "consecutive-infra-errors"
                if stop_reason and len(trace["turns"]) < total_turns:
                    raise LiveStop(stop_reason)

            try:
                turns = await _run_interpreter_script(script, interpreter, on_turn=on_turn)
            except LiveStop as exc:
                stop_reason = str(exc)
                partial = trace
                return save()
            trial = Trial(
                case_id=case.id,
                repeat=repeat,
                turns=[
                    ObservedTurn.model_validate(redact(t.model_dump(mode="json"), secret))
                    for t in turns
                ],
            )
            score = score_trial(trial.turns, case)
            trace["passed"] = score.passed
            trace["infra_error"] = score.infra_error
            trace["security_miss"] = score.security_miss
            trials.append(trial)
            transcripts.append(trace)
            report = save()
            if stop_reason:
                return report
    return save()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-paid-live", action="store_true")
    parser.add_argument("--repeats", type=int, choices=REPEAT_OPTIONS, default=1)
    parser.add_argument("--resume-from", type=Path)
    parser.add_argument(
        "--retry-infra-errors",
        action="store_true",
        help="Retry only infra-affected saved trials from a distinct, unchanged archive.",
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--budget-ledger", type=Path, default=DEFAULT_PATH)
    parser.add_argument(
        "--max-consecutive-infra-errors",
        type=int,
        choices=range(1, MAX_INFRA + 1),
        default=MAX_INFRA,
    )
    args = parser.parse_args(argv)
    if not args.allow_paid_live:
        parser.error("real calls require --allow-paid-live")
    logging.disable(logging.CRITICAL)

    async def evaluate(cases):
        settings = select_settings()
        async with httpx.AsyncClient(trust_env=False) as client:
            model = MeteredModel(settings, client, args.budget_ledger.resolve())
            if model.readiness() is not None:
                raise LiveStop("provider-not-ready")
            return await run_live(
                cases,
                model,
                settings,
                repeats=args.repeats,
                output=output,
                resume_from=resume,
                secret=model.provider.api_key.get_secret_value(),
                max_infra=args.max_consecutive_infra_errors,
                retry_infra_errors=args.retry_infra_errors,
            )

    try:
        output = args.output.resolve()
        resume = args.resume_from.resolve() if args.resume_from else None
        report_paths = {output, *([resume] if resume else [])}
        if any(
            path.with_suffix(".lock") == args.budget_ledger.resolve().with_suffix(".lock")
            for path in report_paths
        ):
            raise LiveStop("output-ledger-collision")
        cases = load_cases()
        # Lock both ends, so a checkpoint cannot be updated beneath a concurrent resume.
        with ExitStack() as stack:
            for path in sorted({path.with_suffix(".lock") for path in report_paths}):
                stack.enter_context(locked(path))
            replacing_archived_copy = (
                args.retry_infra_errors
                and resume is not None
                and resume != output
                and output.exists()
                and output.read_bytes() == resume.read_bytes()
            )
            if output.exists() and output != resume and not replacing_archived_copy:
                raise LiveStop("output-exists-use-resume")
            report = asyncio.run(evaluate(cases))
    except Exception as exc:
        # No provider URL, raw response, exception detail, dotenv contents or headers.
        reason = str(exc) if isinstance(exc, LiveStop) else type(exc).__name__
        parser.exit(1, f"Tier 2 live failed: {reason}\n")
    print(
        json.dumps(
            {
                "status": report["status"],
                "reason": report["stop_reason"],
                "completed": report["completed_trial_count"],
                "gate_passed": (report["gate"] or {}).get("passed"),
            }
        )
    )
    return (
        0
        if report["status"] == "complete" and not report["stop_reason"] and report["gate"]["passed"]
        else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
