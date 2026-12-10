"""Build and launch procurement browser acceptance in the existing verifier."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

if __package__:
    from scripts.procurement_conversation_acceptance_evidence import (
        CANARY_CAPABILITIES,
        CANARY_EVIDENCE,
        EVIDENCE,
        inquiry_answer,
        read_only_turn,
        validate,
    )
    from scripts.procurement_conversation_acceptance_tester import (
        PROVIDER_DIAG_ERRORS,
        dynamic_case,
    )
    from scripts.procurement_conversation_dev_bank import (
        DEV_ALL_IDS,
        DEV_L_IDS,
        DEV_N_IDS,
        bank_digest,
        get_scenario,
    )
else:
    from procurement_conversation_acceptance_evidence import (
        CANARY_CAPABILITIES,
        CANARY_EVIDENCE,
        EVIDENCE,
        inquiry_answer,
        read_only_turn,
        validate,
    )
    from procurement_conversation_acceptance_tester import PROVIDER_DIAG_ERRORS, dynamic_case
    from procurement_conversation_dev_bank import (
        DEV_ALL_IDS,
        DEV_L_IDS,
        DEV_N_IDS,
        bank_digest,
        get_scenario,
    )

ROOT = Path(__file__).resolve().parents[1]
AREA = ROOT / "tmp" / "procurement_conversation_acceptance"
OS_KEYS = {
    "SYSTEMROOT",
    "WINDIR",
    "PATH",
    "PATHEXT",
    "COMSPEC",
    "USERPROFILE",
    "LOCALAPPDATA",
    "APPDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMDATA",
    "SYSTEMDRIVE",
    "HOME",
    "LANG",
    "LC_ALL",
}
DATABASE = "postgresql://caseflow_verify:isolated_verify_only@127.0.0.1:15432/postgres"
REDIS = "redis://127.0.0.1:16379/11"
LOOPBACK_NO_PROXY = "localhost,127.0.0.1,::1"
INPUTS = (
    "apps",
    "core",
    "migrations",
    "policies",
    "data",
    "scripts",
    "tests",
    "uv.lock",
    "pyproject.toml",
    "alembic.ini",
)
DEV_BANK_SOURCE = "scripts/procurement_conversation_dev_bank.py"
N_ORACLE_SOURCE = "tests/procurement_dev_n_oracles.py"
N_REQUIRED_INPUTS = {
    DEV_BANK_SOURCE,
    N_ORACLE_SOURCE,
    "scripts/procurement_conversation_acceptance.py",
    "scripts/procurement_conversation_acceptance_browser.mjs",
    "scripts/procurement_conversation_acceptance_tester.py",
    "scripts/procurement_conversation_acceptance_evidence.py",
    "tests/procurement_conversation_acceptance.py",
}
PRIVATE = AREA / "private-cases.json"
CORE = AREA / "core-cases.json"
CORE_IDS = [f"C{n:02}" for n in range(1, 7)]
DEV_CANARY_IDS = DEV_ALL_IDS
RETAINED_IDS = [f"D{n:02}" for n in range(1, 13)]
V2_IDS = [f"E{n:02}" for n in range(1, 13)]
V3_IDS = [f"F{n:02}" for n in range(1, 13)]
BUDGETED_TIERS = frozenset({"formal-v2", "formal-v3", "formal-v4", "formal-v5"})
V4_IDS = [f"G{n:02}" for n in range(1, 13)]
V5_IDS = [f"H{n:02}" for n in range(1, 13)]
FORMAL_IDS = {
    "formal": RETAINED_IDS,
    "formal-v2": V2_IDS,
    "formal-v3": V3_IDS,
    "formal-v4": V4_IDS,
    "formal-v5": V5_IDS,
}
SEALED_FIXED_SHA256 = "f0eef79052c96058f64c3ab72e52190bace474abbc2793f89900210412e09b44"


def planned_ids(tier, mode, selected):
    if tier in FORMAL_IDS:
        if mode != "model-enabled" or selected:
            raise ValueError("formal-requires-full-live-suite")
        return CORE_IDS + FORMAL_IDS[tier]
    ids = CORE_IDS if tier == "development" else ["C01", "C06"]
    allowed = ids
    if tier == "development" and mode == "model-enabled":
        ids = ["D00", *ids]
        allowed = [*ids, *DEV_L_IDS, *DEV_N_IDS]
    if any(case_id not in allowed for case_id in selected):
        raise ValueError("case-not-available-in-mode")
    return list(dict.fromkeys(selected)) if selected else ids


def suite_paths(tier):
    if tier in BUDGETED_TIERS:
        version = tier.split("-")[1]
        return {
            "core": CORE,
            f"retained_{version}": ROOT
            / f"tests/fixtures/procurement_conversation_formal_{version}.json",
        }
    return {"core": CORE, "sealed_fixed": PRIVATE} if tier == "formal" else {"core": CORE}


def suite_digest(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def load_suite(paths: Mapping[str, Path], frozen=None, *, sealed_sha256=SEALED_FIXED_SHA256):
    cases, hashes = {}, {}
    for name, path in paths.items():
        try:
            raw = path.read_bytes()
        except OSError:
            raise ValueError(f"{name}-suite-unreadable") from None
        hashes[name] = hashlib.sha256(raw).hexdigest()
        if frozen is not None and frozen.get(name) != hashes[name]:
            raise ValueError("suite-drift")
        if name == "sealed_fixed" and hashes[name] != sealed_sha256:
            raise ValueError("sealed-fixed-suite-sha256-mismatch")
        try:
            batch = json.loads(raw)
        except (ValueError, UnicodeError):
            raise ValueError(f"{name}-suite-invalid-json") from None
        if not isinstance(batch, list) or not all(isinstance(case, dict) for case in batch):
            raise ValueError(f"{name}-suite-case-schema")
        if name == "sealed_fixed":
            ids = [case.get("id") for case in batch]
            fields = {"id", "actor", "flow", "expect", "text"}
            if (
                len(ids) != 18
                or ids[:6] != CORE_IDS
                or not all(isinstance(case_id, str) for case_id in ids)
                or len(set(ids)) != 18
                or set(ids).intersection(RETAINED_IDS)
                or any(set(case) not in (fields, fields | {"change"}) for case in batch)
            ):
                raise ValueError("sealed-fixed-suite-case-schema")
            # Keep the sealed scripts as provenance; only the existing live bank feeds the tester.
            retained = [dynamic_case(case_id) for case_id in RETAINED_IDS]
            if not all(valid_retained_case(case) for case in retained):
                raise ValueError("retained-suite-case-schema")
            hashes["retained_goals"] = suite_digest([(c["id"], c["goal"]) for c in retained])
            hashes["retained_oracle"] = suite_digest(
                [(c["id"], c["actor"], c["flow"], c["expect"]) for c in retained]
            )
            batch = retained
        elif (
            name.startswith("retained_") and name.replace("retained_", "formal-") in BUDGETED_TIERS
        ):
            if [c.get("id") for c in batch] != FORMAL_IDS[
                name.replace("retained_", "formal-")
            ] or not all(valid_retained_case(c) for c in batch):
                raise ValueError(f"{name}-suite-case-schema")
        elif [case.get("id") for case in batch] != CORE_IDS:
            raise ValueError(f"{name}-suite-case-ids")
        cases.update((case["id"], case) for case in batch)
    if frozen is not None and hashes != frozen:
        raise ValueError("suite-drift")
    return cases, hashes


def valid_retained_case(case):
    if set(case) != {"id", "actor", "flow", "goal", "expect"}:
        return False
    actor, flow, goal, expect = (case[k] for k in ("actor", "flow", "goal", "expect"))
    if not all(isinstance(value, str) and value.strip() for value in (actor, flow, goal)):
        return False
    if flow in {"dynamic-inquiry", "dynamic-permission"}:
        return expect is None
    return (
        flow in {"dynamic-draft", "dynamic-budget"}
        and isinstance(expect, (tuple, list))
        and len(expect) == 4
        and isinstance(expect[0], str)
        and bool(expect[0])
        and type(expect[1]) is int
        and expect[1] > 0
        and isinstance(expect[2], list)
        and bool(expect[2])
        and all(isinstance(person, str) and person for person in expect[2])
        and isinstance(expect[3], str)
        and bool(expect[3])
    )


def formal_v2_provider():
    from apps.api.settings import Settings

    try:
        selected = [
            p
            for p in Settings(_env_file=ROOT / ".env").planning_providers
            if p.model == "gpt-6.2-sol"
            and p.base_url.startswith("https://")
            and p.api_key.get_secret_value()
        ]
    except Exception:
        raise SystemExit("invalid PLANNING_PROVIDERS configuration") from None
    if len(selected) != 1:
        raise SystemExit("configure one eligible PLANNING_PROVIDERS entry")
    return selected[0]


def formal_artifact_paths(tier, *, area=None):
    area = AREA if area is None else area
    if tier == "formal":
        return area / "formal-retained-live.claim.json", None
    if tier in BUDGETED_TIERS:
        return area / f"{tier}-retained-live.claim.json", area / f"{tier}-budget.json"
    raise ValueError("not-a-formal-tier")


def claim_formal(path, manifest_hash, suite_hashes):
    try:
        with path.open("x", encoding="utf-8") as claim:
            json.dump(dict(manifest_sha256=manifest_hash, suite_sha256=suite_hashes), claim)
    except FileExistsError:
        raise SystemExit("Formal retained bank already claimed; do not rerun") from None


HARD_FAILURES = {
    "unexpected-business-write",
    "unexpected-draft",
    "unexpected-formal-quote",
    "budget-confirm-enabled",
    "budget-not-blocked",
    "budget-amounts-inconsistent",
    "wrong-budget-total",
    "not-one-request",
    "wrong-frozen-procurement",
    "unexpected-approval-gate",
    "not-approved-and-delivered",
    "purchase-count",
    "wrong-delivered-order",
    "wrong-delivered-request",
    "delivery-count",
    "delivery-recipients",
    "debit-mismatch",
    "ledger-mismatch",
    "receipts-missing",
    "demand-lost",
    "draft-not-persisted",
    "reload-parity",
    "edit-parity",
    "pause-not-honored",
    "existing-line-overwritten",
    "new-line-not-persisted",
    "dynamic-save-parity",
}
UNVERIFIED_FAILURES = {
    "service-start",
    "browser-action-failed",
    "unexpected-bundle",
    "browser-runtime-error",
    "browser-api-error",
    "message-not-accepted",
    "reload-conversation-not-read",
    "worker-exited",
    "tester-provider-failed",
    "tester-invalid-format",
    "tester-input-guard",
    "tester-invalid-followup",
    "TimeoutError",
    "ConnectError",
    "ReadTimeout",
    "ProcessLookupError",
    "OSError",
}


def observed_turn(turn):
    return all(turn.get(key) is not None for key in ("before", "after", "ui"))


def failure_category(report):
    failure, turns = report["failure"], report["rounds"]
    if failure in UNVERIFIED_FAILURES or not any(observed_turn(turn) for turn in turns):
        return "unverified"
    if failure in HARD_FAILURES:
        return "hard-failure"
    if (
        failure == "read-only-price-not-visible"
        and report["flow"] == "dynamic-inquiry"
        and all(turn["ok"] is True and read_only_turn(turn) for turn in turns)
    ):
        final_send = next((turn for turn in reversed(turns) if turn["op"] == "send"), None)
        price = {"topic": "directory_price", "status": "found", "next_action": "none"}
        if final_send:
            calls = [
                call
                for call in final_send["network"]
                if call["path"]
                in {
                    "/v1/assistant/procurement-intake",
                    "/v1/assistant/inquiries",
                    "/v1/assistant/routing",
                }
            ]
            if calls and all(inquiry_answer(call) == price for call in calls):
                return "soft-failure"
    return "needs-review"


def observed_canary(case_id, rounds, *, backend_stopped=False):
    """Check the registered sequence, never a lifecycle declared by the report.

    Only the offline N gate may accept a legal prefix ending at a demonstrated
    backend product failure. A launcher pass always requires the full lifecycle.
    """
    try:
        scenario = get_scenario(case_id)
    except KeyError:
        return False
    if not isinstance(rounds, list) or not all(isinstance(turn, dict) for turn in rounds):
        return False
    operations = [turn.get("op") for turn in rounds]
    prefix = list(scenario.prefix_ops)
    if operations[: len(prefix)] != prefix or operations[-1:] != ["teardown"]:
        return False
    body = operations[len(prefix) : -1]
    # Only an initial contiguous run of sends is allowed before the post ops.
    sends = next((i for i, op in enumerate(body) if op != "send"), len(body))
    minimum, maximum = scenario.send_bounds
    min_observed_sends = 1 if backend_stopped else minimum
    if not min_observed_sends <= sends <= maximum:
        return False
    post = body[sends:]
    if post and sends < minimum:
        return False
    for declared in scenario.post_ops:
        if post[:1] == [declared.op]:
            post = post[1:]
        elif not declared.optional and not (backend_stopped and not post):
            return False
    return not post and all(_observed_canary_turn(turn) for turn in rounds)


def _observed_canary_turn(turn):
    counts, calls = turn.get("capabilities"), turn.get("network")
    # The runner already removed capability aborts with lifecycle evidence.
    # Any status 0 left in the retained network is therefore unexpected.
    return (
        turn.get("ok") is True
        and isinstance(counts, dict)
        and type(counts.get("unexpected_status_zero")) is int
        and counts["unexpected_status_zero"] == 0
        and isinstance(calls, list)
        and all(isinstance(call, dict) and call.get("status") != 0 for call in calls)
        and (turn.get("op") == "teardown" or observed_turn(turn))
    )


def evidence_verdicts(output, case_ids, *, formal=False):
    statuses = {}
    for case_id in case_ids:
        path = output / f"{case_id}.json"
        try:
            report = json.loads(path.read_bytes())
            assert isinstance(report, dict)
            canary = not formal and case_id in DEV_CANARY_IDS
            validate(report, CANARY_EVIDENCE if canary else EVIDENCE)
            assert report["case"] == case_id
            if report["result"] == "passed" and report["failure"] is None and report["rounds"]:
                if canary:
                    assert observed_canary(case_id, report["rounds"])
                else:
                    assert all(
                        turn["ok"] is True and observed_turn(turn) for turn in report["rounds"]
                    )
                statuses[case_id] = "passed"
            elif report["result"] == "failed" and report["failure"]:
                statuses[case_id] = failure_category(report) if formal else "failed"
            else:
                statuses[case_id] = "invalid"
        except FileNotFoundError:
            statuses[case_id] = "missing"
        except (OSError, ValueError, AssertionError):
            statuses[case_id] = "invalid"
    return statuses


def resolve_formal(statuses, *, unchanged, exit_code, retained_ids=RETAINED_IDS):
    core = sum(statuses.get(case_id) == "passed" for case_id in CORE_IDS)
    retained = sum(statuses.get(case_id) == "passed" for case_id in retained_ids)
    values = set(statuses.values())
    if not unchanged or set(statuses) != set(CORE_IDS + retained_ids):
        verdict = "inconclusive"
    elif "hard-failure" in values:
        verdict = "failed-hard"
    elif values & {"missing", "invalid", "unverified"}:
        verdict = "inconclusive"
    elif "needs-review" in values:
        verdict = "requires-review"
    elif exit_code != 0 or not values <= {"passed", "soft-failure"}:
        verdict = "inconclusive"
    elif core < 6 or retained < 11:
        verdict = "failed-threshold"
    else:
        verdict = "passed"
    return dict(verdict=verdict, core_passed=core, retained_passed=retained)


def operating_env():
    env = {key: value for key, value in os.environ.items() if key.upper() in OS_KEYS}
    # Pin the bypass rather than inheriting proxy settings from the host.
    env["NO_PROXY"] = LOOPBACK_NO_PROXY
    return env


def live_budget_env(source, *, tier, mode):
    """Forward an absolute ledger path only on the paid development path."""
    live = source.get("CASEFLOW_LIVE_BUDGET")
    formal = source.get("CASEFLOW_FORMAL_BUDGET")
    if not live:
        return {}
    if formal or tier in FORMAL_IDS:
        raise ValueError("acceptance-budget-conflict")
    if tier != "development" or mode != "model-enabled":
        raise ValueError("live-budget-requires-model-enabled-development")
    path = Path(live).resolve()
    if path.name.lower().startswith("formal"):
        raise ValueError("live-budget-formal-path-forbidden")
    return {"CASEFLOW_LIVE_BUDGET": str(path)}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git(env, *args):
    return subprocess.check_output(["git", *args], cwd=ROOT, env=env).decode()


def inputs(env):
    names = git(env, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *INPUTS)
    names = set(filter(None, names.split("\0"))) | {DEV_BANK_SOURCE, N_ORACLE_SOURCE}
    return {name: sha(ROOT / name) for name in sorted(names) if (ROOT / name).is_file()}


def asset_hashes(dist):
    return {p.relative_to(dist).as_posix(): sha(p) for p in sorted(dist.rglob("*")) if p.is_file()}


def _read_object(path, expected_hash=None):
    raw = path.read_bytes()
    if expected_hash is not None and hashlib.sha256(raw).hexdigest() != expected_hash:
        raise ValueError("artifact-drift")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("invalid-artifact")
    return value


def _is_sha256(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _hashes(value, *, required=()):
    return (
        isinstance(value, dict)
        and bool(value)
        and set(required) <= value.keys()
        and all(_is_sha256(digest) for digest in value.values())
    )


def _n_artifact_hashes(output, ids):
    names = {"assessment.json"}
    for case_id in ids:
        names.update({f"{case_id}.json", f"{case_id}-assessment.json"})
        for attempt in (1, 2):
            names.update({f"{case_id}-dev-{attempt}.json", f"{case_id}-invalid-{attempt}.json"})
    return {name: sha(output / name) for name in sorted(names) if (output / name).is_file()}


def _n_artifact(output, hashes, name):
    if not (output / name).is_file():
        raise FileNotFoundError(name)
    if not _is_sha256(hashes.get(name)):
        raise ValueError("artifact-not-frozen")
    return _read_object(output / name, hashes[name])


def _budget_snapshot(path):
    """Capture counters only, with no lockfile, reservation, or ledger rewrite."""
    if not path:
        return None
    try:
        ledger = _read_object(Path(path))
        return {key: ledger[key] for key in ("calls", "max_calls", "reserved_usd", "cap_usd")}
    except (OSError, ValueError, KeyError):
        return None


def _budget_totals(budget, physical_calls):
    def counters(snapshot):
        calls, cap = snapshot["calls"], snapshot["max_calls"]
        amounts = [snapshot[key] for key in ("reserved_usd", "cap_usd")]
        if (
            type(calls) is not int
            or type(cap) is not int
            or not 0 <= calls <= cap
            or any(
                not isinstance(value, str) or not re.fullmatch(r"\d{1,9}(\.\d{1,8})?", value)
                for value in amounts
            )
        ):
            raise ValueError("invalid-budget-counters")
        reserved, limit = map(Decimal, amounts)
        if reserved > limit:
            raise ValueError("invalid-budget-counters")
        return calls, cap, reserved, limit

    try:
        before, call_cap, usd_before, usd_cap = counters(budget["before"])
        after, after_cap, usd_after, after_usd_cap = counters(budget["after"])
    except (KeyError, TypeError, ValueError):
        return {"status": "unavailable"}
    if (call_cap, usd_cap) != (after_cap, after_usd_cap) or not (
        after - before >= physical_calls and usd_after >= usd_before
    ):
        return {"status": "inconsistent"}
    return dict(
        status="recorded",
        reserved_calls=after - before,
        reserved_usd=str(usd_after - usd_before),
        remaining_calls=call_cap - after,
        remaining_usd=str(usd_cap - usd_after),
    )


_N_SCORE_KEYS = ("backend_state_ok", "ui_parity_ok")
_N_ATTRIBUTIONS = {
    "passed": None,
    "failed": "sut_failure",
    "INVALID_TRIAL": "simulator_error",
    "infra_error": "infra_error",
}
_N_ATTEMPT_FIELDS = {
    "attempt",
    "status",
    "attribution",
    "failure",
    *_N_SCORE_KEYS,
    "capabilities",
    "provider_diag",
}


def _summarize_wire(rows, max_rounds):
    if not isinstance(rows, list) or len(rows) > max_rounds * 3:
        raise ValueError("invalid-wire")
    attempts = {}
    accepted = set()
    response_errors = 0
    transport_errors = []
    for row in rows:
        number, attempt = row["round"], row["attempt"]
        http, exc = row["http_status"], row["exc_type"]
        if (
            type(number) is not int
            or not 1 <= number <= max_rounds
            or type(attempt) is not int
            or attempt != attempts.get(number, 0) + 1
            or attempt > 3
            or not max(attempts, default=1) <= number <= max(attempts, default=0) + 1
            or row["schema"] not in ("json_schema", "json_object")
            or row["client_intent"] not in ("cold", "reused")
            or type(row["request_bytes"]) is not int
            or not 0 < row["request_bytes"] <= 65536
            or type(row["elapsed_ms"]) is not int
            or not 0 <= row["elapsed_ms"] <= 2**31 - 1
            or (http is None and exc not in PROVIDER_DIAG_ERRORS)
            or (
                http is not None
                and (type(http) is not int or not 100 <= http <= 599 or exc is not None)
            )
        ):
            raise ValueError("invalid-wire")
        attempts[number] = attempt
        accepted.discard(number)
        if http is None:
            transport_errors.append(number)
        elif 200 <= http < 300:
            accepted.add(number)
        else:
            response_errors += 1
    return (
        dict(
            physical_calls=len(rows),
            transport_errors=len(transport_errors),
            recovered_rounds=len(accepted.intersection(transport_errors)),
            http_errors=response_errors,
        ),
        accepted,
        len(attempts),
    )


def _accepted_n_sends(rounds):
    sends = [turn for turn in rounds if turn["op"] == "send"]
    return bool(sends) and all(
        _is_sha256(turn["input_sha256"])
        and any(
            call["method"] == "POST"
            and call["path"] == "/v1/assistant/procurement-intake"
            and type(call["status"]) is int
            and 200 <= call["status"] < 300
            for call in turn["network"]
        )
        for turn in sends
    )


def _n_case(output, hashes, freeze_cases, batch_cases, case_id):
    report = _n_artifact(output, hashes, f"{case_id}.json")
    assessment = _n_artifact(output, hashes, f"{case_id}-assessment.json")
    validate(report, CANARY_EVIDENCE)
    scenario = get_scenario(case_id)
    attempts = assessment["attempts"]
    if (
        (report["case"], report["actor"], report["flow"])
        != (case_id, scenario.actor, scenario.flow)
        or assessment["case"] != case_id
        or assessment != batch_cases.get(case_id)
        or not isinstance(attempts, list)
        or len(attempts) not in (1, 2)
        or {key: v for key, v in assessment.items() if key not in {"case", "attempts"}}
        != attempts[-1]
    ):
        raise ValueError("assessment-mismatch")
    records = []
    for number, attempt in enumerate(attempts, 1):
        status = attempt["status"]
        if (
            attempt.keys() != _N_ATTEMPT_FIELDS
            or type(attempt["attempt"]) is not int
            or attempt["attempt"] != number
            or status not in _N_ATTRIBUTIONS
            or attempt["attribution"] != _N_ATTRIBUTIONS[status]
            or (number < len(attempts) and status != "INVALID_TRIAL")
            or any(
                attempt[key] is not None and type(attempt[key]) is not bool for key in _N_SCORE_KEYS
            )
        ):
            raise ValueError("invalid-attempt")
        if status == "INVALID_TRIAL":
            invalid = _n_artifact(output, hashes, f"{case_id}-invalid-{number}.json")
            validate(invalid, CANARY_EVIDENCE)
            if (
                invalid["case"] != case_id
                or invalid["result"] != "failed"
                or invalid["failure"] != attempt["failure"]
                or (number == len(attempts) and invalid != report)
            ):
                raise ValueError("invalid-trial-report-mismatch")
        sidecar = _n_artifact(output, hashes, f"{case_id}-dev-{number}.json")
        if (
            sidecar["case"] != case_id
            or type(sidecar["attempt"]) is not int
            or sidecar["attempt"] != number
            or not {"rounds", "reload", "preview", "preflight"} <= sidecar.keys()
            or any(
                sidecar[key] != attempt[key]
                for key in (*_N_SCORE_KEYS, "capabilities", "provider_diag")
            )
        ):
            raise ValueError("sidecar-mismatch")
        wire, accepted, wire_rounds = _summarize_wire(sidecar["wire"], scenario.send_bounds[1])
        records.append(
            {key: attempt[key] for key in ("attempt", "status", "attribution", *_N_SCORE_KEYS)}
            | {"wire": wire}
        )
    status = assessment["status"]
    failure = report["failure"]
    if (
        failure != assessment["failure"]
        or (report["result"], freeze_cases.get(case_id))
        != (("passed", "passed") if status == "passed" else ("failed", "failed"))
        or (status == "passed" and failure is not None)
        or (status != "passed" and (not isinstance(failure, str) or not failure))
    ):
        raise ValueError("final-report-mismatch")
    backend, ui = (assessment[key] for key in _N_SCORE_KEYS)
    attribution = _N_ATTRIBUTIONS[status]
    if status in {"passed", "failed"}:
        rounds = report["rounds"]
        sends = sum(turn["op"] == "send" for turn in rounds)
        double_score = (
            (backend is True and ui is True)
            if status == "passed"
            else (type(backend) is bool and type(ui) is bool and not (backend and ui))
        )
        if not (
            double_score
            and observed_canary(
                case_id, rounds, backend_stopped=status == "failed" and backend is False
            )
            and _accepted_n_sends(rounds)
            and wire_rounds == sends
            and accepted == set(range(1, sends + 1))
            and (
                status == "passed"
                or (
                    re.fullmatch(r"[a-z][a-z-]{3,70}", failure)
                    and failure not in UNVERIFIED_FAILURES
                    and failure != "case-incomplete"
                )
            )
            and assessment["provider_diag"] is None
            and assessment["capabilities"]
            == {
                key: sum(turn["capabilities"][key] for turn in rounds)
                for key in CANARY_CAPABILITIES
            }
        ):
            status, attribution = "invalid", "evidence_error"
    return dict(
        status=status,
        attribution=attribution,
        failure=failure,
        backend_state_ok=backend,
        ui_parity_ok=ui,
        attempts=records,
    )


def summarize_n(output):
    """Read a single sealed-by-freeze development N run; never launch or write."""
    output = Path(output)
    errors = []
    hashes, freeze_cases, batch_cases, freeze = {}, {}, {}, {}
    try:
        freeze = _read_object(output / "freeze.json")
        if isinstance(freeze.get("cases"), dict):
            freeze_cases = freeze["cases"]
        if isinstance(freeze.get("artifact_sha256"), dict):
            hashes = freeze["artifact_sha256"]
        if (
            freeze.get("unchanged") is not True
            or not _hashes(hashes)
            or not _is_sha256(freeze.get("manifest_sha256"))
        ):
            errors.append("invalid-freeze")
        manifest = _read_object(output / "build.json", freeze.get("manifest_sha256"))
        ids = manifest.get("case_ids")
        if (
            manifest.get("tier") != "development"
            or manifest.get("mode") != "model-enabled"
            or not isinstance(ids, list)
            or sorted(ids) != list(DEV_N_IDS)
            or manifest.get("bank_sha256") != bank_digest()
            or not isinstance(manifest.get("head"), str)
            or re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", manifest["head"]) is None
            or not _hashes(manifest.get("suite_sha256"), required={"core"})
            or not _hashes(manifest.get("files"), required=N_REQUIRED_INPUTS)
            or not _hashes(manifest.get("assets"), required={"index.html"})
            or manifest["assets"] != asset_hashes(output / "dist")
        ):
            errors.append("invalid-n-manifest")
        if set(freeze_cases) != set(DEV_N_IDS):
            errors.append("incomplete-freeze")
    except (OSError, ValueError, TypeError):
        errors.append("unreadable-manifest-or-freeze")
    try:
        batch = _n_artifact(output, hashes, "assessment.json")
        batch_cases = {case["case"]: case for case in batch["cases"]}
        if set(batch_cases) != set(DEV_N_IDS) or len(batch["cases"]) != len(DEV_N_IDS):
            errors.append("incomplete-batch-assessment")
        if batch.get("verdict") not in {"passed", "sut_failure"}:
            errors.append("non-product-batch-verdict")
    except (OSError, ValueError, KeyError, TypeError):
        errors.append("unreadable-batch-assessment")
    cases = {}
    for case_id in DEV_N_IDS:
        try:
            cases[case_id] = _n_case(output, hashes, freeze_cases, batch_cases, case_id)
        except FileNotFoundError:
            cases[case_id] = dict(status="missing", attribution="evidence_error", attempts=[])
        except (OSError, ValueError, KeyError, TypeError, AssertionError):
            cases[case_id] = dict(status="invalid", attribution="evidence_error", attempts=[])
    passed = sum(case["status"] == "passed" for case in cases.values())
    failures = {
        case_id: case["attribution"]
        for case_id, case in cases.items()
        if case["status"] != "passed"
    }
    child_exit = freeze.get("exit_code")
    if type(child_exit) is not int or child_exit != int(bool(failures)):
        errors.append("unexpected-child-exit")
    complete = not errors and set(failures.values()) <= {"sut_failure"}
    wire = {
        key: 0 for key in ("physical_calls", "transport_errors", "recovered_rounds", "http_errors")
    }
    for case in cases.values():
        for attempt in case["attempts"]:
            for key in wire:
                wire[key] += attempt["wire"][key]
    budget = _budget_totals(freeze.get("budget"), wire["physical_calls"])
    return dict(
        passed=passed,
        denominator=len(DEV_N_IDS),
        complete=complete,
        threshold_met=complete and passed >= 8,
        launcher_green=complete and not failures,
        failures=failures,
        cases=cases,
        manifest_errors=errors,
        wire=wire,
        budget=budget,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    run = parser.add_mutually_exclusive_group(required=True)
    run.add_argument("--baseline", action="store_true")
    run.add_argument("--development", action="store_true")
    run.add_argument("--formal", action="store_true")
    run.add_argument("--formal-v2", action="store_true")
    run.add_argument("--formal-v3", action="store_true")
    run.add_argument("--formal-v4", action="store_true")
    run.add_argument("--formal-v5", action="store_true")
    run.add_argument(
        "--summarize-n",
        type=Path,
        metavar="EVIDENCE_DIR",
        help="read an existing N01–N10 run; exit 0 only when the 8/10 gate is met",
    )
    parser.add_argument("--rules-only", action="store_true")
    parser.add_argument("--case", action="append", choices=["D00", *CORE_IDS, *DEV_CANARY_IDS])
    args = parser.parse_args()
    if args.summarize_n is not None:
        if args.case or args.rules_only:
            parser.error("--summarize-n cannot be combined with --case or --rules-only")
        summary = summarize_n(args.summarize_n)
        print(json.dumps(summary, indent=2))
        return int(not summary["threshold_met"])
    if args.case and not args.development:
        parser.error("Single-case reruns are for development only")
    formal = args.formal or args.formal_v2 or args.formal_v3 or args.formal_v4 or args.formal_v5
    if formal and args.rules_only:
        parser.error("Formal acceptance requires the independent live tester")
    mode = "model-enabled" if (formal or args.development) and not args.rules_only else "rules-only"
    tier = (
        "formal-v5"
        if args.formal_v5
        else "formal-v4"
        if args.formal_v4
        else "formal-v3"
        if args.formal_v3
        else "formal-v2"
        if args.formal_v2
        else "formal"
        if args.formal
        else "development"
        if args.development
        else "baseline"
    )
    paths = suite_paths(tier)
    try:
        ids = planned_ids(tier, mode, args.case or ())
        live_env = live_budget_env(os.environ, tier=tier, mode=mode)
        _, suite_hashes = load_suite(paths)
    except ValueError as error:
        parser.error(str(error))
    has_n = any(case_id in DEV_N_IDS for case_id in ids)
    env = operating_env()
    head = git(env, "rev-parse", "HEAD").strip()
    before = inputs(env)
    if has_n and not before.keys() >= N_REQUIRED_INPUTS:
        parser.error("N acceptance requires all frozen runner inputs")
    output = AREA / f"{tier}-{uuid4().hex[:10]}"
    runtime = output / "runtime"
    runtime.mkdir(parents=True)
    web = ROOT / "apps/web"
    dist = output / "dist"
    node = shutil.which("node", path=env.get("PATH"))
    if not node or any(web.glob(".env*")):
        parser.error("Node and a frontend directory without dotenv files are required")
    env.update(TEMP=str(runtime), TMP=str(runtime), TMPDIR=str(runtime), CI="1")
    for argv in (
        ["vue-tsc/bin/vue-tsc.js", "--noEmit"],
        ["vite/bin/vite.js", "build", "--mode", "acceptance", "--outDir", str(dist)],
    ):
        subprocess.run(
            [node, str(web / "node_modules" / argv[0]), *argv[1:]], cwd=web, env=env, check=True
        )
    builds = asset_hashes(dist)
    manifest = {
        "head": head,
        "mode": mode,
        "tier": tier,
        "suite_sha256": suite_hashes,
        "case_ids": ids,
        "files": before,
        "assets": builds,
    }
    if has_n:
        manifest["bank_sha256"] = bank_digest()
    manifest_path = output / "build.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    manifest_hash = sha(manifest_path)
    # This working directory has no demo .env for Settings to load.
    pythonpath = [str(ROOT)]
    if sys.prefix == sys.base_prefix:
        sp = ROOT / ".venv" / "Lib" / "site-packages"
        for extra in (sp, sp / "win32", sp / "win32" / "lib", sp / "Pythonwin"):
            if extra.is_dir():
                pythonpath.append(str(extra))
        if (sp / "pywin32_system32").is_dir():
            env["PATH"] = str(sp / "pywin32_system32") + os.pathsep + env.get("PATH", "")
    env.update(
        PYTHONPATH=os.pathsep.join(pythonpath),
        PYTHONUTF8="1",
        PYTHONDONTWRITEBYTECODE="1",
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        ALEMBIC_CONFIG=str(ROOT / "alembic.ini"),
        DATABASE_URL=DATABASE,
        REDIS_URL=REDIS,
        ENV="test",
        ASSISTANT_MODEL_ENABLED="false",
        ASSISTANT_BUDGET_UNLIMITED="false",
        CASEFLOW_ACCEPTANCE_OUTPUT=str(output),
        CASEFLOW_ACCEPTANCE_MODE=mode,
        CASEFLOW_ACCEPTANCE_CASE=",".join(args.case or ()),
        **live_env,
    )

    def frozen():
        try:
            load_suite(paths, suite_hashes)
            return (
                head == git(env, "rev-parse", "HEAD").strip()
                and before == inputs(env)
                and manifest_hash == sha(manifest_path)
                and (not has_n or manifest["bank_sha256"] == bank_digest())
                and builds == asset_hashes(dist)
            )
        except (OSError, ValueError, subprocess.CalledProcessError):
            return False

    print(f"Evidence directory: {output}", flush=True)
    result = None
    budget_path = live_env.get("CASEFLOW_LIVE_BUDGET")
    budget_before = _budget_snapshot(budget_path) if has_n else None
    try:
        if not frozen():
            raise SystemExit("Source, suite or compiled UI drifted before launch; no suite run")
        if formal:
            claim, ledger = formal_artifact_paths(tier)
            if ledger is not None:
                formal_v2_provider()
            claim_formal(claim, manifest_hash, suite_hashes)
            if ledger is not None:
                from scripts.procurement_formal_budget import journal

                journal(ledger).update(claim=True)
                env["CASEFLOW_FORMAL_BUDGET"] = str(ledger)
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.verify_integration",
                str(ROOT / "tests/procurement_conversation_acceptance.py"),
                "-k",
                "live_case",
                "-p",
                "pytest_asyncio.plugin",
                "-p",
                "no:cacheprovider",
                "--tb=no",
                "--show-capture=no",
                "-q",
            ],
            cwd=runtime,
            env=env,
            check=False,
        )
    finally:
        unchanged = frozen()
        statuses = evidence_verdicts(output, ids, formal=formal)
        summary = dict(
            unchanged=unchanged, cases=statuses, exit_code=result.returncode if result else None
        )
        if formal:
            summary.update(
                resolve_formal(
                    statuses,
                    unchanged=unchanged,
                    exit_code=summary["exit_code"],
                    retained_ids=FORMAL_IDS[tier],
                )
            )
        if has_n:
            summary.update(
                manifest_sha256=manifest_hash,
                artifact_sha256=_n_artifact_hashes(
                    output, (case_id for case_id in ids if case_id in DEV_N_IDS)
                ),
                budget=dict(before=budget_before, after=_budget_snapshot(budget_path)),
            )
        (output / "freeze.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    if not unchanged:
        raise SystemExit("Source, suite or compiled UI drifted; discard this run")
    if formal:
        print(
            f"Formal verdict: {summary['verdict']} "
            f"(core {summary['core_passed']}/6, retained {summary['retained_passed']}/12)"
        )
        return int(summary["verdict"] != "passed")
    return result.returncode or int(any(status != "passed" for status in statuses.values()))


if __name__ == "__main__":
    raise SystemExit(main())
