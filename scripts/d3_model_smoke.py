"""Safe preflight by default. Explicit approval runs two isolated observation-loop cases."""

import argparse
import json
import os
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

from apps.api.settings import get_settings
from core.assistant.model import ConfiguredModel

from scripts.model_smoke_budget import SmokeBudget


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approved", action="store_true")
    args = parser.parse_args()
    settings = get_settings()
    model = ConfiguredModel(settings)
    reason = model.readiness()
    print(
        json.dumps(
            {
                "configured": bool(model.provider and model.provider.api_key.get_secret_value()),
                "model": model.model,
                "pricing_configured": bool(
                    model.provider
                    and model.provider.input_usd_per_million is not None
                    and model.provider.output_usd_per_million is not None
                ),
                "authorized": args.approved and reason is None,
                "blocking_reason": reason,
                "planned_cases": 2,
                "max_model_calls": 6,
                "max_tool_calls": 12,
                "max_output_tokens": 5400,
                "configured_budget_usd": settings.assistant_budget_usd,
                "configured_round_usd": settings.assistant_round_usd,
                "network_calls": 0,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    if not args.approved:
        return
    # An approved batch needs its own pinned budget; the deployment-wide unlimited switch
    # (ASSISTANT_BUDGET_UNLIMITED) must never authorize an evaluation run.
    pinned = bool(settings.assistant_budget_id) and settings.assistant_budget_usd > 0
    if (
        reason
        or not pinned
        or settings.assistant_budget_usd > 0.12
        or settings.assistant_round_usd > 0.06
    ):
        raise SystemExit(
            "Smoke requires configured authorized total <= USD 0.12 and round <= USD 0.06."
        )
    # The sole database owner/lifecycle remains scripts.verify_integration.
    journal = Path("tmp/model-smoke-budgets").resolve() / (
        "d3-" + sha256(settings.assistant_budget_id.encode()).hexdigest() + ".json"
    )
    SmokeBudget(journal, settings.assistant_budget_id, settings.assistant_budget_usd).update(
        claim=True
    )
    subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.verify_integration",
            "tests/d3_model_smoke.py",
            "-v",
            "-s",
            "--tb=short",
        ],
        env={
            **os.environ,
            "CASEFLOW_D3_SMOKE_APPROVED": "yes",
            "CASEFLOW_D3_CALL_JOURNAL": str(journal),
            "CASEFLOW_D3_EVIDENCE_DIR": str(journal.with_suffix(".evidence")),
        },
        check=True,
    )


if __name__ == "__main__":
    main()
