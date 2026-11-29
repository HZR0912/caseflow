"""Bounded real-model sample of the conversation-first procurement path.

Not collected by default; run by explicit path with CASEFLOW_ASSISTANT_SAMPLE_APPROVED=yes.
It uses the operator's configured provider exactly as the application does. The bound is
structural: the page sends at most two turns and the application limits each run to three
model calls, so a batch makes at most six paid calls. The flow stops when the 办理单 is
generated: no confirmation, submission, order or payment. A run without a usable suggestion
fails; it is never reported as a pass.
"""

import asyncio
import json
import os
import shutil
import subprocess
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest
from apps.api.settings import Settings
from core.assistant.model import ConfiguredModel
from core.assistant.protocol import MAX_MODEL_CALLS

from tests.d4_browser_acceptance import D4Application
from tests.p5_browser_acceptance import ROOT
from tests.test_p0_p1_http_closure import closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration

GOALS = [
    "为我准备一席持续集成工具，用于研发构建。请查证后提出采购建议。",
    "为我准备一席 ci-seat 持续集成席位，用于研发构建。",
]
MAX_CALLS = len(GOALS) * MAX_MODEL_CALLS


class SampleApplication(D4Application):
    def __init__(self, c):
        super().__init__(c)
        real = Settings()
        model = ConfiguredModel(real)
        assert model.readiness() is None, "assistant model is not ready in the configuration"
        providers = [
            {**p.model_dump(mode="json"), "api_key": p.api_key.get_secret_value()}
            for p in real.planning_providers
        ]
        self.env.update(
            PLANNING_PROVIDERS=json.dumps(providers),
            ASSISTANT_MODEL_ENABLED="true",
            ASSISTANT_BUDGET_UNLIMITED=str(real.assistant_budget_unlimited).lower(),
            ASSISTANT_BUDGET_ID=real.assistant_budget_id,
            ASSISTANT_BUDGET_USD=str(real.assistant_budget_usd),
            ASSISTANT_ROUND_USD=str(real.assistant_round_usd),
            MOCKCORP_PROVIDER_GRANT_SECRET=c["holder"][0].provider_grant_secret.get_secret_value(),
        )
        # Labels only; no endpoint or key is written to evidence.
        self.model = {
            "provider": model.name,
            "model": model.model,
            "cumulative_cap": "none" if model.uncapped() else "configured",
            "round_usd": real.assistant_round_usd,
        }


async def test_real_model_conversation_reaches_a_generated_sheet(procurement):
    assert os.environ.get("CASEFLOW_ASSISTANT_SAMPLE_APPROVED") == "yes", "approval required"
    c = procurement
    live = SampleApplication(c)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    evidence = Path(
        os.environ.get("CASEFLOW_ASSISTANT_SAMPLE_OUTPUT")
        or ROOT / "tmp" / "assistant-model-sample"
    )
    await asyncio.to_thread(evidence.mkdir, parents=True, exist_ok=True)
    try:
        await live.start()
        before = c["store"].snapshot(c["tenant"])
        output = live.output / "model-sample"
        runtime = live.output / "browser-runtime"
        runtime.mkdir(exist_ok=True)
        result = await asyncio.to_thread(
            subprocess.run,
            [shutil.which("node"), str(ROOT / "scripts/assistant_model_sample.mjs")],
            env={
                # The browser process needs no provider configuration.
                **{k: v for k, v in live.env.items() if k != "PLANNING_PROVIDERS"},
                "CASEFLOW_ASSISTANT_SAMPLE": json.dumps(
                    {"baseUrl": live.url, "output": str(output), "goals": GOALS}
                ),
                "TMP": str(runtime),
                "TEMP": str(runtime),
            },
            cwd=ROOT,
            capture_output=True,
            encoding="utf-8",
            timeout=130,
        )
        (output / "stdout.log").write_text(result.stdout, encoding="utf-8")
        (output / "stderr.log").write_text(result.stderr, encoding="utf-8")
        report = json.loads((output / "network-and-result.json").read_text(encoding="utf-8"))
        async with c["service"].connection() as conn:
            runs = await (
                await conn.execute(
                    "SELECT status,mode,model_calls,tool_calls,input_tokens,output_tokens,"
                    "usage_known,reserved_usd,reported_cost_usd FROM assistant_runs "
                    "ORDER BY created_at"
                )
            ).fetchall()
            ledgers = await (
                await conn.execute("SELECT count(*) AS n FROM assistant_model_budgets")
            ).fetchone()
            approvals = await (
                await conn.execute(
                    "SELECT count(*) AS n FROM approval_requests WHERE tenant=%s", (c["tenant"],)
                )
            ).fetchone()
        after = c["store"].snapshot(c["tenant"])
        calls = sum(r["model_calls"] for r in runs)
        summary = {
            "run_at": stamp,
            "scope": "one procurement conversation, stops at the generated 办理单",
            "model": live.model,
            "bound": {"max_sends": len(GOALS), "max_model_calls": MAX_CALLS},
            "result": report["result"],
            "sheet_generated": report["sheet_generated"],
            "sends": len(report["sends"]),
            "model_calls": calls,
            "tool_calls": sum(r["tool_calls"] for r in runs),
            "reserved_usd": str(sum((r["reserved_usd"] for r in runs), Decimal(0))),
            "reported_estimate_usd": str(sum((r["reported_cost_usd"] for r in runs), Decimal(0))),
            "provider_invoice_usd": None,
            "runs": [
                {k: (str(v) if isinstance(v, Decimal) else v) for k, v in r.items()} for r in runs
            ],
            "cumulative_ledger_rows": ledgers["n"],
            "approval_requests_created": approvals["n"],
            "supplier_business_state_unchanged": after == before,
            "browser_exit_code": result.returncode,
            "page_evidence": str(output),
        }
        (evidence / f"summary-{stamp}.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print("assistant model sample:", json.dumps(summary, ensure_ascii=False))
        assert calls <= MAX_CALLS, summary
        assert result.returncode == 0, result.stderr + "\n" + str(output)
        assert report["sheet_generated"], report["sends"]
        assert approvals["n"] == 0 and after == before
        assert (
            live.api.poll() is None and live.worker.poll() is None and live.supplier.poll() is None
        )
    finally:
        await live.close()
