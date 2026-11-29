"""One explicitly requested live parsing sample; never a service or rule pass rate."""

import argparse
import asyncio
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
from apps.api.settings import Settings
from core.graph.onboarding import OnboardingFacts, PlanningRequest
from core.graph.providers import FallbackInterpreter

SUITE_PATH = Path(__file__).resolve().parent / "suites/p9_model.json"


class OneCall:
    def __init__(self, client):
        self.client = client
        self.calls = []

    async def post(self, **kwargs):
        if self.calls:
            raise ValueError("one_live_call_limit")
        row = {"requested_model": kwargs["json"]["model"], "max_completion_tokens": 512}
        self.calls.append(row)
        kwargs["json"] = {**kwargs["json"], "max_tokens": 512}
        kwargs["timeout"] = 30
        try:
            response = await self.client.post(**kwargs)
            row["http_status"] = response.status_code
            if response.is_success:
                body = response.json()
                row["response_model"] = body.get("model")
                usage = body.get("usage", {})
                row["usage"] = {
                    k: usage[k]
                    for k in ("prompt_tokens", "completion_tokens", "total_tokens")
                    if type(usage.get(k)) is int
                }
                choice = body["choices"][0]
                row["finish_reason"] = choice.get("finish_reason")
                content = choice["message"].get("content")
                if isinstance(content, str):
                    row["content_sha256"] = hashlib.sha256(content.encode()).hexdigest()
                    parsed = OnboardingFacts.model_validate_json(content)
                    values = parsed.model_dump(mode="json")
                    row["model_fields"] = {
                        key: values[key] for key in ("permission", "start_date", "email_domain")
                    }
                    row["invented_people_count"] = len(parsed.employees)
                    row["resource_ids_absent"] = (
                        parsed.repo_id is None and parsed.project_id is None
                    )
            return response
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
            row["error_type"] = type(exc).__name__
            raise


async def run(output):
    settings = Settings()
    suite_path = SUITE_PATH
    sample = json.loads(suite_path.read_text(encoding="utf-8"))
    report = {
        "evidence_kind": "live_model_parsing",
        "started_at": datetime.now(UTC).isoformat(),
        "scenario_id": sample["id"],
        "suite_sha256": hashlib.sha256(suite_path.read_bytes()).hexdigest(),
        "business_execution": False,
        "cost": "not_estimated; provider invoice authoritative",
        "calls": [],
    }
    if not settings.planning_providers:
        report.update(status="not_run", reason="no_configured_provider", passed=False)
    else:
        provider = settings.planning_providers[0]
        async with httpx.AsyncClient() as client:
            meter = OneCall(client)
            interpreter = FallbackInterpreter([provider], client=meter)
            request = PlanningRequest(text=sample["text"], today=sample["today"])
            facts = await interpreter.understand(request)
            values = facts.model_dump(mode="json")
            raw = meter.calls[0] if meter.calls else {}
            checks = {
                "actual_provider_used": interpreter.name == provider.name,
                **{
                    f"expected_{key}": values[key] == value
                    for key, value in sample["expect"].items()
                },
                "no_invented_people": not sample["expect_no_people"] or not facts.employees,
                "no_invented_resources": all(
                    values[key] is None for key in sample["expect_absent"]
                ),
                "complete_response": bool(meter.calls)
                and meter.calls[0].get("finish_reason") == "stop",
                "raw_model_expected_fields": all(
                    raw.get("model_fields", {}).get(key) == value
                    for key, value in sample["expect"].items()
                ),
                "raw_model_no_invented_people": raw.get("invented_people_count") == 0,
                "raw_model_no_resource_ids": raw.get("resource_ids_absent") is True,
            }
            report.update(
                calls=meter.calls,
                checks=checks,
                passed=all(checks.values()),
                status="evaluated",
                interpreter=interpreter.name,
                scope="one synthetic onboarding parsing sample; no generalization claim",
            )
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("output exists; preserve earlier model evidence")
    return asyncio.run(run(args.output))


if __name__ == "__main__":
    raise SystemExit(main())
