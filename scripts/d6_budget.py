"""D6 uses the proven fee journal; API, browser, failures and retries share one path."""

import asyncio
import hashlib
import json
import os
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from core.assistant.model import ConfiguredModel

from scripts.model_smoke_budget import SmokeBudget, locked

ROOT = Path(__file__).resolve().parents[1]
BUDGET_ID = "d6-cumulative-fee-capped-20261108"
BUDGET_USD = Decimal("0.45")
ROUND_USD = 0.06
JOURNAL = ROOT / "tmp/d6-20261108/model-call-budget.json"


def apply_approved_cap_increase():
    """Apply the approved USD .15 addition once, retaining the original fee history."""
    if not JOURNAL.is_file():
        raise RuntimeError("D6 cumulative ledger missing; reconcile history before any paid call")
    with locked(JOURNAL):
        raw = JOURNAL.read_bytes()
        saved = json.loads(raw)
        if saved.get("budget_id") != BUDGET_ID or saved.get("max_calls") is not None:
            raise RuntimeError("Unrecognized D6 cap history")
        if Decimal(saved["cap_usd"]) == BUDGET_USD:
            return saved
        if Decimal(saved["cap_usd"]) != Decimal(".30"):
            raise RuntimeError("Unrecognized D6 cap history")
        saved.setdefault("cap_changes", []).append(
            dict(
                time=datetime.now(UTC).isoformat(),
                authorization="user-20261108-d6-add-usd-0.15-total-usd-0.45",
                from_usd=saved["cap_usd"],
                to_usd=str(BUDGET_USD),
                previous_sha256=hashlib.sha256(raw).hexdigest(),
                calls=saved["calls"],
                reserved_usd=saved["reserved_usd"],
            )
        )
        saved["cap_usd"] = str(BUDGET_USD)
        temporary = JOURNAL.with_suffix(".new")
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(saved, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, JOURNAL)
        return saved


def budget():
    return SmokeBudget(JOURNAL, BUDGET_ID, BUDGET_USD, calls=None)


class BudgetedModel(ConfiguredModel):
    async def complete(self, context):
        saved = await asyncio.to_thread(budget().update, amount=self.reservation(context))
        record = dict(
            call=saved["calls"],
            time=datetime.now(UTC).isoformat(),
            batch=os.environ.get("CASEFLOW_D6_BATCH", "unspecified"),
            provider=self.name,
            model=self.model,
            budget_id=BUDGET_ID,
            budget_cap_usd=str(BUDGET_USD),
            application_budget_usd=getattr(self.settings, "assistant_budget_usd", None),
            round_usd=self.settings.assistant_round_usd,
            reserved_usd=saved["reservations"][-1]["usd"],
            remaining_usd=str(BUDGET_USD - Decimal(saved["reserved_usd"])),
            context_sha256=hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest(),
        )
        try:
            reply = await super().complete(context)
            record.update(
                status="response_received",
                finish_reason=reply.finish_reason,
                input_tokens=reply.input_tokens,
                output_tokens=reply.output_tokens,
                estimated_usd=str(self.cost(reply)) if self.cost(reply) is not None else None,
            )
            try:
                value = json.loads(reply.content)
                goal = value.get("personnel_goal") if isinstance(value, dict) else None
                if isinstance(goal, dict):
                    record["personnel_selection"] = {
                        k: goal.get(k)
                        for k in (
                            "operation",
                            "person",
                            "context",
                            "handover",
                            "effective_text",
                            "expires_text",
                            "target_role_text",
                        )
                    }
            except (ValueError, TypeError):
                record["selection_schema"] = "not_json_object"
            return reply
        except BaseException as exc:
            record.update(status="failed_reserved", error_type=type(exc).__name__)
            raise
        finally:
            target = JOURNAL.with_suffix(".attempts")
            target.mkdir(exist_ok=True)
            with (target / f"call-{saved['calls']:05}.json").open("x", encoding="utf-8") as out:
                json.dump(record, out, indent=2)
                out.flush()
                os.fsync(out.fileno())
