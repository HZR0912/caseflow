"""Opt-in real D5 HR branches sharing the original cumulative fee ledger."""

import argparse
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from apps.api.settings import get_settings
from core.assistant.model import ConfiguredModel

from scripts.d5_budget import (
    BUDGET_ID,
    BUDGET_USD,
    ROUND_USD,
    apply_approved_cap_increase,
    budget,
    reconcile_legacy,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approved", action="store_true")
    parser.add_argument("--apply-approved-budget-increase", action="store_true")
    args = parser.parse_args()
    if args.apply_approved_budget_increase:
        reconcile_legacy()
        apply_approved_cap_increase()
    settings = get_settings()
    settings.assistant_model_enabled = True
    settings.assistant_budget_id = BUDGET_ID
    settings.assistant_budget_usd = float(BUDGET_USD)
    settings.assistant_round_usd = ROUND_USD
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
                "blocking_reason": reason,
                "approved": args.approved,
                "max_calls": None,
                "max_reserved_usd": float(BUDGET_USD),
                "round_usd": ROUND_USD,
                "network_calls": 0,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    if not args.approved:
        return
    if reason:
        raise SystemExit("Local provider pricing/configuration required; no model calls made.")
    reconcile_legacy()
    budget().update(claim=True)
    batch = os.environ.get(
        "CASEFLOW_D5_BATCH", "d5-api-" + datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    )
    subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.verify_integration",
            "tests/d5_model_smoke.py",
            "-v",
            "-s",
            "--tb=short",
        ],
        env={
            **os.environ,
            "CASEFLOW_D5_SMOKE_APPROVED": "yes",
            "CASEFLOW_D5_BATCH": batch,
            "CASEFLOW_D5_EVIDENCE": os.environ.get(
                "CASEFLOW_D5_EVIDENCE", str(Path("tmp") / batch)
            ),
        },
        check=True,
    )


if __name__ == "__main__":
    main()
