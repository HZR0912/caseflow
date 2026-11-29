"""D4 preflight plus the single approved fee-capped real-model group; no hidden retries."""

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from apps.api.settings import get_settings
from core.assistant.model import ConfiguredModel

from scripts.d4_budget import BUDGET_ID, BUDGET_USD, JOURNAL, ROUND_USD, budget


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approved", action="store_true")
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    settings = get_settings()
    settings.assistant_model_enabled = True
    settings.assistant_budget_id = BUDGET_ID
    settings.assistant_budget_usd = float(BUDGET_USD)
    settings.assistant_round_usd = ROUND_USD
    model = ConfiguredModel(settings)
    ready = model.readiness()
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
                "blocking_reason": ready,
                "approved": args.approved,
                # Call count is unlimited by the 2026-11-07 authorization; fees are not.
                "max_calls": None,
                "max_reserved_usd": 0.24,
                "round_usd": 0.06,
                "network_calls": 0,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    if not args.approved:
        return
    if ready:
        raise SystemExit("Local provider pricing/configuration required; no model calls made.")
    evidence = args.evidence or Path("tmp") / (
        "d4-model-" + datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d-%H%M%S")
    )
    evidence.mkdir(parents=True, exist_ok=False)
    saved = budget().update(claim=True)
    print(
        json.dumps(
            {
                "journal": str(JOURNAL),
                "prior_calls": saved["calls"],
                "prior_reserved_usd": saved["reserved_usd"],
            }
        ),
        flush=True,
    )
    env = {
        **os.environ,
        "CASEFLOW_D4_SMOKE_APPROVED": "yes",
        "CASEFLOW_D4_BATCH": evidence.name,
        "CASEFLOW_D4_EVIDENCE_DIR": str(evidence / "model-evidence"),
    }
    # Database creation, migrations and cleanup belong solely to the existing verifier.
    subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.verify_integration",
            "tests/d4_model_browser.py" if args.browser else "tests/d4_model_smoke.py",
            "-v",
            "-s",
            "--tb=short",
        ],
        env=env,
        check=True,
    )


if __name__ == "__main__":
    main()
