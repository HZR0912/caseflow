"""D7 independent persistent fee reservations; never borrow D3-D6 journals."""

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
BUDGET_ID = "d7-cumulative-fee-capped-20261109"
BUDGET_USD = Decimal("0.30")
ROUND_USD = 0.06
JOURNAL = ROOT / "tmp/d7-20261109/model-call-budget.json"


def budget():
    return SmokeBudget(JOURNAL, BUDGET_ID, BUDGET_USD, calls=None)


class BudgetedModel(ConfiguredModel):
    async def complete(self, context):
        saved = await asyncio.to_thread(budget().update, amount=self.reservation(context))
        record = dict(
            call=saved["calls"],
            time=datetime.now(UTC).isoformat(),
            provider=self.name,
            model=self.model,
            budget_id=BUDGET_ID,
            application_budget_usd=self.settings.assistant_budget_usd,
            round_usd=self.settings.assistant_round_usd,
            reserved_usd=saved["reservations"][-1]["usd"],
            context_sha256=hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest(),
            provider_invoice_usd=None,
        )
        try:
            reply = await super().complete(context)
            record.update(
                status="response_received",
                input_tokens=reply.input_tokens,
                output_tokens=reply.output_tokens,
                estimated_usd=str(self.cost(reply)) if self.cost(reply) is not None else None,
            )
            return reply
        except BaseException as exc:
            record.update(status="failed_reserved", error_type=type(exc).__name__)
            raise
        finally:
            attempts = JOURNAL.with_suffix(".attempts")
            attempts.mkdir(exist_ok=True)
            with (attempts / f"call-{saved['calls']:05}.json").open("x", encoding="utf-8") as out:
                json.dump(record, out, indent=2)
                out.flush()
                os.fsync(out.fileno())
