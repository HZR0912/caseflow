"""Build auditable D9 indices from preserved results; never call a model or alter verdicts."""

import hashlib
import json
import re
import subprocess
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from scripts.d6_verify import fingerprint

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "tmp/d9-20261109"
DOCS = ROOT / "docs"
DATE = "2026-11-09"
PAGES = {
    "P01": "p7-f7ba42ac05",
    "O01": "p7-bdbf93e410",
    "O02": "p7-23a2e482d0",
    "F01": "d6-model-offboarding-cc0b5059ac",
    "R01": "d6-model-role_change-2c698367e0",
    "R02": "d6-model-temporary_access-02935d8b8b",
}


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(path, value):
    with path.open("x", encoding="utf-8") as out:
        json.dump(value, out, ensure_ascii=False, indent=2)


def rel(path):
    return path.relative_to(ROOT).as_posix()


def main():
    commands = []
    for path in sorted(OUT.glob("*.json")):
        data = read(path)
        if not isinstance(data, dict) or "command" not in data:
            continue
        log = path.with_suffix(".log")
        text = log.read_text(encoding="utf-8") if log.exists() else ""
        commands.append(
            dict(
                name=path.stem,
                command=data["command"],
                started=data["started"],
                finished=data.get("finished"),
                exit_code=data.get("exit_code"),
                source_before=data["source"]["sha256"],
                source_after=data.get("source_after", {}).get("sha256"),
                configuration=data.get("configuration"),
                record=rel(path),
                log=rel(log),
                summaries=re.findall(
                    r"^.*(?:\d+ passed|\d+ failed|\d+ errors|no tests ran).*$", text, re.M
                ),
            )
        )
    save(DOCS / f"d9-command-index-{DATE}.json", commands)

    baseline, final = read(OUT / "baseline-source.json"), fingerprint()
    changed = {
        p: dict(before=baseline["files"].get(p), after=final["files"].get(p))
        for p in sorted(set(baseline["files"]) | set(final["files"]))
        if baseline["files"].get(p) != final["files"].get(p)
    }
    runtime_changes = {
        p: v
        for p, v in changed.items()
        if p.startswith(("apps/", "core/", "policies/", "migrations/"))
    }
    assert set(runtime_changes) == {
        "apps/web/src/workspace.css",
        "core/assistant/model.py",
        "core/assistant/runs.py",
    }
    dist = {rel(p): sha(p) for p in sorted((ROOT / "apps/web/dist").rglob("*")) if p.is_file()}
    frozen = read(OUT / "regression-r1-selection.json")
    shards = [read(OUT / f"regression-final-shard-{i}-selection.json") for i in range(4)]
    sets = [set(s["unique_nodeids"]) for s in shards]
    assert set.union(*sets) == set(frozen["unique_nodeids"])
    assert sum(map(len, sets)) == len(set.union(*sets))
    shard_commands = [read(OUT / f"regression-final-shard-{i}.json") for i in range(4)]
    runtime_prefixes = ("apps/", "core/", "policies/", "migrations/")
    final_runtime = {p: h for p, h in final["files"].items() if p.startswith(runtime_prefixes)}
    regression_runtime = {
        p: h for p, h in final_runtime.items() if p != "apps/web/src/workspace.css"
    }
    for command in shard_commands:
        assert command.get("finished")
        for phase in ("source", "source_after"):
            runtime = {
                p: h for p, h in command[phase]["files"].items() if p.startswith(runtime_prefixes)
            }
            assert {
                p: h for p, h in runtime.items() if p != "apps/web/src/workspace.css"
            } == regression_runtime
    supplemental = {
        line.strip()
        for line in (OUT / "supplemental-collect-r1.log").read_text(encoding="utf-8").splitlines()
        if line.startswith("tests/") and "::test_" in line
    }
    frozen_nodes = set(frozen["unique_nodeids"])
    assert len(supplemental) == 40
    coverage = dict(
        frozen_unique_integration_nodes=len(frozen["unique_nodeids"]),
        final_shards=[
            dict(
                index=s["index"],
                modules=s["modules"],
                unique_nodes=len(s["unique_nodeids"]),
                command=f"regression-final-shard-{s['index']}",
                exit_code=shard_commands[s["index"]]["exit_code"],
                runtime_matches_final_except_post_regression_css=True,
                post_regression_visual_css=(
                    final_runtime["apps/web/src/workspace.css"]
                    != shard_commands[s["index"]]["source_after"]["files"].get(
                        "apps/web/src/workspace.css"
                    )
                ),
            )
            for s in shards
        ],
        disjoint=True,
        union_equals_frozen=True,
        supplemental_unique_nodes=sorted(supplemental),
        supplemental_overlap_with_frozen=len(supplemental & frozen_nodes),
        combined_unique_integration_nodes=len(supplemental | frozen_nodes),
        supplemental_execution_commands=[
            "p2-and-locks-r1",
            "memory-final-r1",
            "protocol-safety-final-r2",
        ],
        final_regression_passed=all(c["exit_code"] == 0 for c in shard_commands),
        interrupted_serial=dict(
            command="regression-r1",
            exit_code=read(OUT / "regression-r1.json")["exit_code"],
            complete=False,
            credited_as_pass=False,
            evidence=rel(OUT / "regression-r1-interruption.json"),
        ),
        additional_complete_modules=[
            "tests/test_saga_integration.py",
            "tests/test_memory_integration.py",
            "tests/test_d9_approval_busy_integration.py",
            "tests/test_database_pools_integration.py",
            "tests/test_d9_protocol_safety_integration.py",
        ],
        counts_policy="Repeated runs overlap; do not sum their passed counts as unique tests.",
    )
    save(
        DOCS / f"d9-verification-selections-{DATE}.json",
        dict(
            verdict="not_passed",
            d10_started=False,
            head=final["head"],
            source=final,
            baseline_source_sha256=baseline["sha256"],
            changed=changed,
            runtime_changes=runtime_changes,
            dotenv_sha256=sha(ROOT / ".env"),
            dist=dist,
            coverage=coverage,
            command_index=f"d9-command-index-{DATE}.json",
        ),
    )
    status = subprocess.check_output(["git", "status", "-sb"], cwd=ROOT).decode("utf-8")
    (OUT / "final-git-status.txt").write_text(status, encoding="utf-8")

    ledger = read(OUT / "model-call-budget.json")
    attempts = [read(p) for p in sorted((OUT / "model-call-budget.attempts").glob("*.json"))]
    assert len(attempts) == ledger["calls"]
    assert {a["call"] for a in attempts} == set(range(1, ledger["calls"] + 1))
    reserved = sum((Decimal(r["usd"]) for r in ledger["reservations"]), Decimal(0))
    assert reserved == Decimal(ledger["reserved_usd"]) <= Decimal(".60")
    known = [a for a in attempts if a.get("estimated_usd") is not None]
    save(
        DOCS / f"d9-budget-{DATE}.json",
        dict(
            budget_id=ledger["budget_id"],
            cap_usd="0.60",
            round_cap_usd="0.06",
            calls=len(attempts),
            cumulative_reserved_usd=str(reserved),
            remaining_reservable_usd=str(Decimal(".60") - reserved),
            usage_estimated_usd=str(sum((Decimal(a["estimated_usd"]) for a in known), Decimal(0))),
            usage_known_calls=len(known),
            usage_unknown_calls=len(attempts) - len(known),
            input_tokens=sum(a.get("input_tokens") or 0 for a in attempts),
            output_tokens=sum(a.get("output_tokens") or 0 for a in attempts),
            provider_invoice_usd=None,
            reservation_is_actual_spend=False,
            status_counts=dict(Counter(a["status"] for a in attempts)),
            schema_counts=dict(Counter(a.get("schema", "not_received") for a in attempts)),
            ledger=rel(OUT / "model-call-budget.json"),
            ledger_sha256=sha(OUT / "model-call-budget.json"),
            attempts_index=[
                dict(
                    call=a["call"],
                    case_id=a["case_id"],
                    batch=a["batch"],
                    reserved_usd=a["reserved_usd"],
                    estimated_usd=a.get("estimated_usd"),
                )
                for a in attempts
            ],
            pricing_basis=(
                "Approved local config: input 0.3/output 1.2 USD per million; "
                "public lookup unavailable."
            ),
            stopped_reason=(
                "P03 final candidate reservation rejected before HTTP: smoke_budget_exhausted"
            ),
        ),
    )

    manifest = read(DOCS / f"d9-model-cases-{DATE}.json")
    cases = []
    for case in manifest["cases"]:
        cid = case["case_id"]
        history = []
        for batch in [
            "model-diagnostic-r1",
            "model-full-r1",
            "model-final-r2",
            "model-P03-final-r3",
        ]:
            path = OUT / batch / (cid + ".json")
            if path.exists():
                d = read(path)
                history.append(
                    dict(
                        batch=batch,
                        outcome=d["outcome"],
                        error=d.get("error"),
                        evidence=rel(path),
                        sha256=sha(path),
                        reasons=[
                            t.get("run", {}).get("result", {}).get("reason") for t in d["turns"]
                        ],
                    )
                )
        if cid in PAGES:
            path = ROOT / "tmp/p5-browser" / PAGES[cid] / "verification.json"
            page = read(path)
            assert page["result"] == "passed"
            verdict = "model_task_correct_and_business_succeeded"
            final_evidence = rel(path)
            applicability = (
                "Final affected P/O page group; unchanged personnel envelope branch for F/R."
            )
        elif cid in {"P02", "P04", "O03", "O04"}:
            verdict = "final_protocol_retest_missing_budget"
            final_evidence = history[-1]["evidence"]
            applicability = (
                "Historical attempt retained; not credited as final protocol acceptance."
            )
        elif cid == "P03":
            verdict = "budget_blocked_before_final_candidate"
            final_evidence = history[-1]["evidence"]
            applicability = (
                "Actual new quantity-two quote observed; final model conclusion not received."
            )
        else:
            verdict = history[-1]["outcome"]
            final_evidence = history[-1]["evidence"]
            applicability = (
                "Personnel model envelope/server/compiler unchanged by final P/O-only change."
            )
        cases.append(
            dict(
                **case,
                attempts=history,
                final_verdict=verdict,
                final_evidence=final_evidence,
                applicability=applicability,
            )
        )
    save(
        DOCS / f"d9-model-results-{DATE}.json",
        dict(
            stage="D9",
            verdict="not_passed",
            independent_cases=16,
            functional_samples_only=True,
            no_general_accuracy_or_SLA_claim=True,
            first_actual_attempt_satisfied=11,
            first_complete_sixteen_batch=dict(name="model-full-r1", passed=12, failed=4),
            second_complete_sixteen_batch=dict(name="model-final-r2", passed=12, failed=4),
            final_applicable_satisfied=11,
            final_gaps=5,
            final_verdict_counts=dict(Counter(c["final_verdict"] for c in cases)),
            cases=cases,
        ),
    )

    started = datetime.fromisoformat(manifest["frozen_at"]).timestamp()
    pages = []
    for p in sorted((ROOT / "tmp/p5-browser").glob("*/verification.json")):
        if p.stat().st_mtime < started:
            continue
        d = read(p)
        files = [
            f
            for f in p.parent.rglob("*")
            if f.is_file()
            and f.suffix in {".png", ".json", ".log"}
            and "browser-runtime" not in f.parts
            and "zoom-profile" not in f.parts
        ]
        pages.append(
            dict(
                root=rel(p.parent),
                verification=rel(p),
                result=d.get("result"),
                scenario=d.get("scenario"),
                batch=d.get("batch"),
                case_id=d.get("case_id"),
                operation=d.get("operation"),
                artifacts=[dict(path=rel(f), sha256=sha(f)) for f in sorted(files)],
            )
        )
    save(
        DOCS / f"d9-evidence-index-{DATE}.json",
        dict(
            generated_at=datetime.now(UTC).isoformat(),
            model_pages={k: f"tmp/p5-browser/{v}/verification.json" for k, v in PAGES.items()},
            browser_roots=pages,
            visual_review="tmp/d9-20261109/visual-review.json",
            visual_business_review="tmp/d9-20261109/visual-business-review.json",
            deterministic_safety=f"d9-safety-evidence-{DATE}.md",
            auxiliary_evidence=[
                dict(path=rel(p), sha256=sha(p))
                for p in [
                    DOCS / f"d9-model-cases-{DATE}.json",
                    OUT / "preflight.json",
                    OUT / "preregistered-fixture-details.json",
                    OUT / "baseline-source.json",
                    OUT / "regression-r1-interruption.json",
                    OUT / "financial-crosscheck-r1-failure.json",
                    OUT / "financial-crosscheck-r2.json",
                    OUT / "visual-review.json",
                    OUT / "visual-business-review.json",
                ]
            ],
            command_index=f"d9-command-index-{DATE}.json",
            protocol_boundaries=dict(
                model_tasks=(
                    "ASGI API + ASGI supplier; real PG/OPA/model HTTPS; no business execution"
                ),
                browser="Real Edge + local HTTP API + PG/OPA + original worker + MockCorp",
                mcp=(
                    "Only actual initialize/list_tools/call_tool plus matching "
                    "business receipts support MCP claims"
                ),
                unknown_injection=(
                    "Supplier MCP exits after real order commit, "
                    "before response; original key reconciliation"
                ),
                substitutes=(
                    "Deterministic ScriptedModel/transport doubles; response barrier "
                    "and controlled quote clock; never real-model credit"
                ),
            ),
        ),
    )
    print("D9 evidence indices written; verdict remains not_passed; no model calls.")


if __name__ == "__main__":
    main()
