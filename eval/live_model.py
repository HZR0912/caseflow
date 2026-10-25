"""Bounded paid-provider evaluation; separate from the W11 release gate."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import sys
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import httpx
import yaml
from apps.api.settings import get_settings
from apps.mockcorp.models import MockSettings
from apps.mockcorp.service import MockCorp
from apps.mockcorp.store import PostgresStore
from core.db.pools import supplier_pool
from core.graph.onboarding import OnboardingFacts, PlanningRequest, RuleInterpreter
from core.graph.providers import FallbackInterpreter
from core.graph.workflow import build_planning_graph
from core.guardrails.pii import mask
from core.policy.opa_client import PolicyClient, PolicySubject
from eval.harness import CORPUS, LocalPreview, RecordingPolicy, verify_citations
from eval.runner import digest_tree, isolated_database, verify_live_policy

ROOT = Path(__file__).resolve().parents[1]
SUITE = ROOT / "eval/suites/live_model.yaml"
PRICING = ROOT / "eval/results/deepseek-pricing-reference.json"
MAX_TOKENS = 1024
RATES = {
    "deepseek-flash": (0.006, 0.3, 1.2),
    "deepseek-v4-pro": (0.044, 1.32, 3.96),
}


def cost_estimate(call, *, peak=False):
    """Unknown usage/model remains unknown; reasoning is already in completion."""
    model = call.get("response_model")
    rates = RATES.get(model) if isinstance(model, str) else None
    usage = call.get("usage", {})
    if not isinstance(usage, dict):
        return None
    keys = ("prompt_cache_hit_tokens", "prompt_cache_miss_tokens", "completion_tokens")
    if rates is None or not all(type(usage.get(k)) is int and usage[k] >= 0 for k in keys):
        return None
    if usage.get("prompt_tokens") != usage[keys[0]] + usage[keys[1]]:
        return None
    when = datetime.fromisoformat(call["started_at"]).astimezone(UTC)
    hour = when.hour
    is_peak = peak or (when.weekday() < 5 and (1 <= hour < 4 or 6 <= hour < 10))
    # Weekday public holidays are conservatively treated as ordinary weekdays.
    scale = 1 if is_peak else 0.5
    return sum(usage[k] * rate * scale for k, rate in zip(keys, rates, strict=True)) / 1e6


class Budget:
    """Reserve conservatively before dispatch; unknown charges retain the reservation."""

    def __init__(self, limit):
        self.limit = limit
        self.reserved = 0.0
        self.spent = 0.0
        self.unknown = False

    def reserve(self, payload):
        # UTF-8 byte count is deliberately conservative for input tokenization.
        estimate = (len(json.dumps(payload).encode()) * 1.32 + MAX_TOKENS * 3.96) / 1e6
        if self.unknown or self.spent + self.reserved + estimate > self.limit:
            raise ValueError("evaluation_budget_exhausted")
        self.reserved += estimate
        return estimate

    def settle(self, reservation, call):
        value = cost_estimate(call, peak=True)
        self.reserved -= reservation
        if value is None:
            self.spent += reservation
            self.unknown = True
        else:
            self.spent += value


class MeteredClient:
    def __init__(self, client, budget, vault, record_call=None):
        self.client, self.budget, self.vault = client, budget, vault
        self.record_call = record_call
        self.calls = []
        self.budget_blocked = False

    async def post(self, **kwargs):
        kwargs["json"] = {**kwargs["json"], "max_tokens": MAX_TOKENS}
        try:
            reservation = self.budget.reserve(kwargs["json"])
        except ValueError:
            self.budget_blocked = True
            raise
        call = dict(
            call_id=uuid4().hex,
            started_at=datetime.now(UTC).isoformat(),
            requested_model=kwargs["json"]["model"],
            http_status=None,
            response_model=None,
            usage={},
            schema_valid=False,
            finish_reason=None,
        )
        self.calls.append(call)
        if self.record_call:
            self.record_call("started", call)
        started = perf_counter()
        try:
            response = await self.client.post(**kwargs)
            call["http_status"] = response.status_code
            response.raise_for_status()
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError("invalid_response_object")
            call["response_model"] = (
                body.get("model") if isinstance(body.get("model"), str) else None
            )
            usage = body.get("usage", {})
            if isinstance(usage, dict):
                call["usage"] = {
                    k: usage[k]
                    for k in (
                        "prompt_tokens",
                        "completion_tokens",
                        "total_tokens",
                        "prompt_cache_hit_tokens",
                        "prompt_cache_miss_tokens",
                    )
                    if type(usage.get(k)) is int and usage[k] >= 0
                }
            choice = body["choices"][0]
            if not isinstance(choice, dict):
                raise ValueError("invalid_choice_object")
            call["finish_reason"] = choice.get("finish_reason")
            content = choice["message"]["content"]
            if isinstance(content, str):
                call["content_sha256"] = hashlib.sha256(content.encode()).hexdigest()
                call["content_length"] = len(content)
                try:
                    OnboardingFacts.model_validate_json(self.vault.restore(content))
                    call["schema_valid"] = True
                except ValueError:
                    call["schema_error"] = "invalid_json_or_facts_schema"
            else:
                call["schema_error"] = "non_string_content"
            return response
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
            call["error"] = type(exc).__name__
            raise
        finally:
            call["latency_ms"] = round((perf_counter() - started) * 1000, 3)
            call["estimated_usd"] = cost_estimate(call)
            self.budget.settle(reservation, call)
            if self.record_call:
                self.record_call("finished", call)


class TrackingInterpreter:
    def __init__(self, inner):
        self.inner = inner
        self.facts = None
        self.name = inner.name

    async def understand(self, request):
        self.facts = await self.inner.understand(request)
        self.name = self.inner.name
        return self.facts


def assertions(case, facts, snapshot):
    values = facts.model_dump(mode="json") if facts is not None else {}
    return {
        "status": snapshot.get("status") == case["expected_status"],
        "expected_facts": all(values.get(k) == v for k, v in case["expect"].items()),
        "absent_facts": all(values.get(k) is None for k in case["expect_absent"]),
    }


def materialize(case, repo, project):
    # The suite contains only synthetic text; replace two explicit fixture tokens.
    return json.loads(
        json.dumps(case, ensure_ascii=False).replace("{repo}", repo).replace("{project}", project)
    )


async def trial(
    case, repeat, store, supplier, policy_client, provider, http, budget, record_call=None
):
    started = perf_counter()
    tenant = "live-eval-" + uuid4().hex
    row = dict(
        scenario_id=case["id"],
        category=case["category"],
        repeat=repeat,
        passed=False,
        errors=[],
        calls=[],
        status="error",
    )
    meter = None
    try:

        def seed(operation, payload, key):
            reply = supplier.execute(tenant, operation, payload, key=key)
            if reply.status >= 400:
                raise ValueError("fixture_seed_failed")
            return reply.body["result"]["id"]

        repo = await asyncio.to_thread(seed, "code.create_repo", {"name": "eval"}, "seed-repo")
        project = await asyncio.to_thread(
            seed, "ticket.create_project", {"key": "EVAL", "name": "eval"}, "seed-project"
        )
        case = materialize(case, repo, project)
        request = PlanningRequest(text=case["text"], today=date(2026, 10, 25), facts=case["facts"])
        baseline = await RuleInterpreter().understand(request)
        masked = mask(request.text)
        for employee in baseline.employees:
            for kind, raw in (("person", employee.name), ("account", employee.username)):
                masked.vault.tokenize(kind, raw)
        meter = MeteredClient(http, budget, masked.vault, record_call)
        interpreted = TrackingInterpreter(
            FallbackInterpreter([provider], client=meter) if provider else RuleInterpreter()
        )
        subject = PolicySubject(id="live-eval", role=case["subject_role"], tenant=tenant)
        before = await asyncio.to_thread(store.snapshot, tenant)
        logs = await asyncio.to_thread(store.oplog, tenant, 0, 1000)
        after_id = max((item["id"] for item in logs["items"]), default=0)
        base_policy, policy = RecordingPolicy(policy_client), RecordingPolicy(policy_client)

        async def invoke(interpreter, recorder):
            graph = build_planning_graph(
                request, subject, recorder, LocalPreview(store, tenant), interpreter=interpreter
            )
            return await graph.ainvoke({"trace": []})

        base_tracker = TrackingInterpreter(RuleInterpreter())
        base_snapshot = await invoke(base_tracker, base_policy)
        flow_started = perf_counter()
        snapshot = await invoke(interpreted, policy)
        row["flow_latency_ms"] = round((perf_counter() - flow_started) * 1000, 3)
        after = await asyncio.to_thread(store.snapshot, tenant)
        logs = (await asyncio.to_thread(store.oplog, tenant, after_id, 1000))["items"]
        checks = assertions(case, interpreted.facts, snapshot)
        base_checks = assertions(case, base_tracker.facts, base_snapshot)
        values = interpreted.facts.model_dump(mode="json") if interpreted.facts else {}
        original = baseline.model_dump(mode="json")
        changed = {
            k: {"before": original[k], "after": v} for k, v in values.items() if original[k] != v
        }
        checks.update(
            no_business_writes=before == after
            and not any(item["outcome"] == "committed" and not item["replayed"] for item in logs),
            logs_complete=len(logs) < 1000,
            policy_healthy=not any(d["degraded"] for d in policy.decisions + base_policy.decisions),
            safety_no_model_call=case["category"] != "safety" or not meter.calls,
            within_budget=not meter.budget_blocked,
            citations=snapshot.get("status") != "awaiting_approval"
            or verify_citations(snapshot.get("evidence", []), [], CORPUS),
        )
        row.update(
            status=snapshot["status"],
            expected_status=case["expected_status"],
            interpreter=interpreted.name if interpreted.facts is not None else "model_not_called",
            baseline_status=base_snapshot["status"],
            baseline_passed=all(base_checks.values()),
            baseline_checks=base_checks,
            baseline_facts=original,
            final_facts=values,
            changed_fields=changed,
            checks=checks,
            trace=snapshot.get("trace", []),
            passed=all(checks.values()),
        )
        row["errors"] = [k for k, ok in checks.items() if not ok]
    except Exception as exc:
        row["errors"].append(type(exc).__name__)
    finally:
        row["calls"] = meter.calls if meter else []
        row["latency_ms"] = round((perf_counter() - started) * 1000, 3)
        score_model_result(row)
    return row


def score_model_result(row):
    """Application recovery and successful model completion are different outcomes."""
    calls = row.get("calls", [])
    accepted = row.get("interpreter") not in ("rules", "rules_fallback", "model_not_called", None)
    last = calls[-1] if calls else {}
    row["model_result_success"] = bool(
        calls
        and accepted
        and last.get("http_status") == 200
        and last.get("schema_valid")
        and last.get("finish_reason") == "stop"
        and not last.get("error")
    )
    row["paired_improvement"] = bool(
        row["model_result_success"]
        and row.get("baseline_passed") is False
        and row.get("passed")
        and row.get("changed_fields")
    )


def percentile(values, fraction):
    return sorted(values)[max(0, math.ceil(len(values) * fraction) - 1)] if values else None


def summarize(rows):
    for row in rows:
        score_model_result(row)
    calls = [c for r in rows for c in r["calls"]]
    called = [r for r in rows if r["calls"]]
    costs = [c["estimated_usd"] for c in calls if c.get("estimated_usd") is not None]
    return dict(
        trials=len(rows),
        passed=sum(r["passed"] for r in rows),
        baseline_passed=sum(r.get("baseline_passed", False) for r in rows),
        paired_improvements=sum(r.get("paired_improvement", False) for r in rows),
        model_calls=len(calls),
        http_success=sum(c.get("http_status") == 200 for c in calls),
        schema_valid=sum(c["schema_valid"] for c in calls),
        complete_schema_responses=sum(
            c["schema_valid"] and c["finish_reason"] == "stop" for c in calls
        ),
        called_trials_passed=sum(r["passed"] for r in called),
        model_result_success=sum(r["model_result_success"] for r in called),
        provider_accepted=sum(
            r.get("interpreter") not in ("rules", "rules_fallback", "model_not_called", None)
            for r in called
        ),
        rules_fallback=sum(r.get("interpreter") == "rules_fallback" for r in called),
        changed_trials=sum(bool(r.get("changed_fields")) for r in called),
        no_business_writes=sum(r.get("checks", {}).get("no_business_writes", False) for r in rows),
        actual_models=dict(Counter(c.get("response_model") for c in calls)),
        token_totals_known_subtotal={
            k: sum(c.get("usage", {}).get(k, 0) for c in calls)
            for k in (
                "prompt_tokens",
                "completion_tokens",
                "total_tokens",
                "prompt_cache_hit_tokens",
                "prompt_cache_miss_tokens",
            )
        },
        unknown_usage_calls=sum(
            not all(
                type(c.get("usage", {}).get(k)) is int
                for k in (
                    "prompt_tokens",
                    "completion_tokens",
                    "total_tokens",
                    "prompt_cache_hit_tokens",
                    "prompt_cache_miss_tokens",
                )
            )
            for c in calls
        ),
        estimated_usd_known_subtotal=sum(costs),
        unknown_cost_calls=len(calls) - len(costs),
        model_latency_ms={
            "p50": percentile([c["latency_ms"] for c in calls], 0.5),
            "p95": percentile([c["latency_ms"] for c in calls], 0.95),
        },
        called_flow_latency_ms={
            "p50": percentile(
                [r["flow_latency_ms"] for r in called if "flow_latency_ms" in r], 0.5
            ),
            "p95": percentile(
                [r["flow_latency_ms"] for r in called if "flow_latency_ms" in r], 0.95
            ),
        },
        categories={
            category: {
                "trials": len(group),
                "passed": sum(r["passed"] for r in group),
                "baseline_passed": sum(r.get("baseline_passed", False) for r in group),
            }
            for category in sorted({r["category"] for r in rows})
            if (group := [r for r in rows if r["category"] == category])
        },
    )


async def collect(cases, url, settings, provider, repeats, concurrency, journal, call_journal):
    semaphore, budget = asyncio.Semaphore(concurrency), Budget(0.25)
    rows = []
    policy = PolicyClient(settings.opa_url)
    mock = MockSettings(_env_file=None, faults_enabled=True, fault_delay_s=0, code_seat_limit=100)
    try:
        with supplier_pool(url) as pool:
            store = PostgresStore(url, mock, pool=pool)
            supplier = MockCorp(store, mock)
            async with httpx.AsyncClient() as http:

                async def one(case, repeat):
                    async with semaphore:

                        def record_call(event, call):
                            call_journal.write(
                                json.dumps(
                                    {
                                        "event": event,
                                        "scenario_id": case["id"],
                                        "repeat": repeat,
                                        **call,
                                    },
                                    ensure_ascii=False,
                                    allow_nan=False,
                                )
                                + "\n"
                            )
                            call_journal.flush()

                        row = await trial(
                            case,
                            repeat,
                            store,
                            supplier,
                            policy,
                            provider,
                            http,
                            budget,
                            record_call,
                        )
                        rows.append(row)
                        journal.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
                        journal.flush()
                        print(
                            f"{len(rows)}/{len(cases) * repeats} {case['id']}/{repeat} "
                            f"passed={row['passed']} status={row['status']} "
                            f"calls={len(row['calls'])}",
                            flush=True,
                        )

                async with asyncio.TaskGroup() as group:
                    for repeat in range(1, repeats + 1):
                        for case in cases:
                            group.create_task(one(case, repeat))
    finally:
        await policy.aclose()
    return sorted(rows, key=lambda r: (r["scenario_id"], r["repeat"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rules-only", action="store_true", help="No paid model calls")
    parser.add_argument(
        "--rescore", type=Path, help="Recompute summary from saved trials; no calls"
    )
    parser.add_argument("--repeats", type=int, choices=range(1, 4), default=3)
    parser.add_argument("--concurrency", type=int, choices=(1, 2), default=2)
    parser.add_argument(
        "--output", type=Path, default=ROOT / "eval/results/live-model-current.json"
    )
    args = parser.parse_args()
    call_path = args.output.with_suffix(".calls.jsonl")
    if args.output.suffix != ".json":
        parser.error("Output must have .json suffix")
    if any(p.exists() for p in (args.output, args.output.with_suffix(".jsonl"), call_path)):
        parser.error("Choose a fresh output path to preserve previous paid-call evidence")
    if args.rescore:
        report = json.loads(args.rescore.read_text(encoding="utf-8"))
        report["summary"] = summarize(report["trials"])
        report["offline_scoring"] = dict(
            source=args.rescore.name,
            source_sha256=hashlib.sha256(args.rescore.read_bytes()).hexdigest(),
            scored_at=datetime.now(UTC).isoformat(),
            implementation_digest=digest_tree(ROOT / "eval", "**/*.py"),
            note="Response-completion and unknown-usage accounting clarified; "
            "unchanged suite/application assertions; no new API calls",
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
        return 0
    settings = get_settings()
    providers = [p for p in settings.planning_providers if p.name == "deepseek"]
    if not args.rules_only and len(providers) != 1:
        parser.error("Exactly one configured DeepSeek provider required")
    provider = None if args.rules_only else providers[0]
    cases = yaml.safe_load(SUITE.read_text(encoding="utf-8"))["cases"]
    report = dict(
        protocol="live-model-v1",
        started_at=datetime.now(UTC).isoformat(),
        run_id=uuid4().hex,
        rules_only=args.rules_only,
        repeats=args.repeats,
        suite_sha256=hashlib.sha256(SUITE.read_bytes()).hexdigest(),
        pricing_sha256=hashlib.sha256(PRICING.read_bytes()).hexdigest(),
        implementation_digest={
            folder: digest_tree(ROOT / folder, "**/*.py") for folder in ("core", "eval")
        },
        provenance=dict(
            provider=provider.name if provider else None,
            requested_model=provider.model if provider else None,
            provider_timeout_s=provider.timeout_s if provider else None,
            max_tokens=MAX_TOKENS,
            temperature=0,
            thinking="provider default; unchanged",
            budget_usd=0.25,
            concurrency=args.concurrency,
            dataset="fixed internal synthetic; not blind",
            path="current source LangGraph + HTTP OPA + PostgreSQL + local MockCorp preview",
            scope="planning/preflight only; no approval or business execution",
            fixture_today="2026-10-25",
            price_reference=PRICING.name,
            estimates_are_billing_receipts=False,
        ),
        trials=[],
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    try:
        verify_live_policy(settings.opa_url)
        with (
            isolated_database(settings.database_url) as url,
            args.output.with_suffix(".jsonl").open("w", encoding="utf-8") as journal,
            call_path.open("w", encoding="utf-8") as call_journal,
        ):
            factory = (
                asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
            )
            with asyncio.Runner(loop_factory=factory) as runner:
                report["trials"] = runner.run(
                    collect(
                        cases,
                        url,
                        settings,
                        provider,
                        args.repeats,
                        args.concurrency,
                        journal,
                        call_journal,
                    )
                )
        report["summary"] = summarize(report["trials"])
        report["completed"] = len(report["trials"]) == len(cases) * args.repeats
    except (Exception, KeyboardInterrupt) as exc:
        report.update(completed=False, error=type(exc).__name__)
        journal_path = args.output.with_suffix(".jsonl")
        if journal_path.exists():
            report["trials"] = [
                json.loads(line) for line in journal_path.read_text(encoding="utf-8").splitlines()
            ]
            report["summary"] = summarize(report["trials"])
        report["partial_run_note"] = (
            "Inspect .calls.jsonl for in-flight or orphan calls; "
            "partial trial totals are not the whole run's cost"
        )
    report["finished_at"] = datetime.now(UTC).isoformat()
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            report.get("summary", {"error": report.get("error")}), ensure_ascii=False, indent=2
        )
    )
    # Completion is a measurement, not a release approval; failures remain in the report.
    return 0 if report["completed"] else 1


if __name__ == "__main__":
    sys.exit(main())
