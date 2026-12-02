"""Build and launch procurement browser acceptance in the existing verifier."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from uuid import uuid4

if __package__:
    from scripts.procurement_conversation_acceptance_evidence import (
        EVIDENCE,
        inquiry_answer,
        read_only_turn,
        validate,
    )
    from scripts.procurement_conversation_acceptance_tester import dynamic_case
else:
    from procurement_conversation_acceptance_evidence import (
        EVIDENCE,
        inquiry_answer,
        read_only_turn,
        validate,
    )
    from procurement_conversation_acceptance_tester import dynamic_case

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
PRIVATE = AREA / "private-cases.json"
CORE = AREA / "core-cases.json"
CORE_IDS = [f"C{n:02}" for n in range(1, 7)]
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
    if tier == "development" and mode == "model-enabled":
        ids = ["D00", *ids]
    if any(case_id not in ids for case_id in selected):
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


def evidence_verdicts(output, case_ids, *, formal=False):
    statuses = {}
    for case_id in case_ids:
        path = output / f"{case_id}.json"
        try:
            report = json.loads(path.read_bytes())
            assert isinstance(report, dict)
            validate(report, EVIDENCE)
            assert report["case"] == case_id
            if report["result"] == "passed" and report["failure"] is None and report["rounds"]:
                assert all(turn["ok"] is True and observed_turn(turn) for turn in report["rounds"])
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


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git(env, *args):
    return subprocess.check_output(["git", *args], cwd=ROOT, env=env).decode()


def inputs(env):
    names = git(env, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *INPUTS)
    return {
        name: sha(ROOT / name)
        for name in sorted(set(filter(None, names.split("\0"))))
        if (ROOT / name).is_file()
    }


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
    parser.add_argument("--rules-only", action="store_true")
    parser.add_argument(
        "--case", action="append", choices=["D00", *(f"C{n:02}" for n in range(1, 7))]
    )
    args = parser.parse_args()
    if args.case and not args.development:
        parser.error("Single-case reruns are for development only")
    formal = args.formal or args.formal_v2 or args.formal_v3 or args.formal_v4 or args.formal_v5
    if formal and args.rules_only:
        parser.error("Formal acceptance requires the independent live tester")
    env = operating_env()
    head = git(env, "rev-parse", "HEAD").strip()
    before = inputs(env)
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
        _, suite_hashes = load_suite(paths)
    except ValueError as error:
        parser.error(str(error))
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
    builds = {
        p.relative_to(dist).as_posix(): sha(p) for p in sorted(dist.rglob("*")) if p.is_file()
    }
    manifest = {
        "head": head,
        "mode": mode,
        "tier": tier,
        "suite_sha256": suite_hashes,
        "case_ids": ids,
        "files": before,
        "assets": builds,
    }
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
    )

    def frozen():
        try:
            load_suite(paths, suite_hashes)
            return (
                head == git(env, "rev-parse", "HEAD").strip()
                and before == inputs(env)
                and manifest_hash == sha(manifest_path)
                and builds
                == {
                    p.relative_to(dist).as_posix(): sha(p)
                    for p in sorted(dist.rglob("*"))
                    if p.is_file()
                }
            )
        except (OSError, ValueError, subprocess.CalledProcessError):
            return False

    print(f"Evidence directory: {output}", flush=True)
    result = None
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
