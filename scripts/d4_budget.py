"""One durable D4 fee group for API smoke, browser runs and diagnosed retries."""

import asyncio
import hashlib
import json
import os
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from core.assistant.model import ConfiguredModel

from scripts.model_smoke_budget import SmokeBudget

ROOT = Path(__file__).resolve().parents[1]
BUDGET_ID = "d4-fee-capped-20261107-group1"
BUDGET_USD = Decimal("0.24")
ROUND_USD = 0.06
# This is the existing cumulative ledger, deliberately independent of batch/output directories.
JOURNAL = ROOT / "tmp/d4-20261107/model-call-budget.json"


def budget():
    if not JOURNAL.is_file():
        raise RuntimeError("D4 cumulative ledger missing; reconcile history before any paid call")
    return SmokeBudget(JOURNAL, BUDGET_ID, BUDGET_USD, calls=None)


class BudgetedModel(ConfiguredModel):
    async def complete(self, context):
        saved = await asyncio.to_thread(budget().update, amount=self.reservation(context))
        record = {
            "call": saved["calls"],
            "time": datetime.now(UTC).isoformat(),
            "batch": os.environ.get("CASEFLOW_D4_BATCH", "unspecified"),
            "provider": self.name,
            "model": self.model,
            "reserved_usd": saved["reservations"][-1]["usd"],
            "context_sha256": hashlib.sha256(
                json.dumps(context, sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest(),
        }
        try:
            reply = await super().complete(context)
            record.update(
                finish_reason=reply.finish_reason,
                input_tokens=reply.input_tokens,
                output_tokens=reply.output_tokens,
                estimated_usd=str(self.cost(reply)) if self.cost(reply) is not None else None,
                status="response_received",
            )
            return reply
        except BaseException as exc:
            record.update(status="failed_reserved", error_type=type(exc).__name__)
            raise
        finally:
            target = JOURNAL.with_suffix(".attempts")
            target.mkdir(exist_ok=True)
            with (target / f"call-{saved['calls']:05}.json").open("x", encoding="utf-8") as out:
                json.dump(record, out, ensure_ascii=False, indent=2)
                out.flush()
                os.fsync(out.fileno())
