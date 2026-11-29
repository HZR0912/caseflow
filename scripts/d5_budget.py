"""One cumulative D5 fee fence, shared by API, browser and diagnosed retries."""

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
BUDGET_ID = "d5-cumulative-fee-capped-20261106"
BUDGET_USD = Decimal("0.30")
ROUND_USD = 0.06
# Keep the original ledger, independent of evidence directories and process restarts.
JOURNAL = ROOT / "tmp/d5-20261106-153455/model-call-budget.json"


def reconcile_legacy():
    """Upgrade only the audited legacy shape; retain every historical reservation."""
    if not JOURNAL.is_file():
        raise RuntimeError("D5 cumulative ledger missing; reconcile history before any paid call")
    with locked(JOURNAL):
        raw = JOURNAL.read_bytes()
        saved = json.loads(raw)
        if "budget_id" in saved:
            return
        if saved != {"calls": 5, "reserved_usd": "0.01790100"}:
            raise RuntimeError("Unrecognized D5 history; manual reconciliation required")
        saved.update(
            budget_id=BUDGET_ID,
            cap_usd="0.12",
            max_calls=None,
            launch_claimed=False,
            reservations=[{"call": 5, "usd": saved["reserved_usd"], "imported_calls": 5}],
            legacy_sha256=hashlib.sha256(raw).hexdigest(),
            legacy_estimated_usd="0.00578790",
            reconciled_at=datetime.now(UTC).isoformat(),
        )
        temporary = JOURNAL.with_suffix(".new")
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(saved, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, JOURNAL)


def apply_approved_cap_increase():
    """Apply the user's 2026-11-08 USD 0.18 addition once, under the original lock."""
    if not JOURNAL.is_file():
        raise RuntimeError("D5 cumulative ledger missing; reconcile history before any paid call")
    with locked(JOURNAL):
        raw = JOURNAL.read_bytes()
        saved = json.loads(raw)
        if saved.get("budget_id") != BUDGET_ID or saved.get("max_calls") is not None:
            raise RuntimeError("Unrecognized D5 cap history")
        if Decimal(saved["cap_usd"]) == BUDGET_USD:
            return saved
        if Decimal(saved["cap_usd"]) != Decimal(".12"):
            raise RuntimeError("Unrecognized D5 cap history")
        saved.setdefault("cap_changes", []).append(
            dict(
                time=datetime.now(UTC).isoformat(),
                authorization="user-20261108-d5-add-usd-0.18-total-usd-0.30",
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
    if not JOURNAL.is_file():
        raise RuntimeError("D5 cumulative ledger missing; reconcile history before any paid call")
    return SmokeBudget(JOURNAL, BUDGET_ID, BUDGET_USD, calls=None)


class BudgetedModel(ConfiguredModel):
    async def complete(self, context):
        saved = await asyncio.to_thread(budget().update, amount=self.reservation(context))
        record = {
            "call": saved["calls"],
            "time": datetime.now(UTC).isoformat(),
            "batch": os.environ.get("CASEFLOW_D5_BATCH", "unspecified"),
            "provider": self.name,
            "model": self.model,
            "budget_id": BUDGET_ID,
            "budget_cap_usd": str(BUDGET_USD),
            "application_budget_usd": getattr(self.settings, "assistant_budget_usd", None),
            "round_usd": getattr(self.settings, "assistant_round_usd", None),
            "reserved_usd": saved["reservations"][-1]["usd"],
            "remaining_usd": str(BUDGET_USD - Decimal(saved["reserved_usd"])),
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
