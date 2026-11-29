"""D9 independent persistent reservations, shared across API and browser processes."""

import asyncio
import hashlib
import json
import os
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from core.assistant.model import ConfiguredModel
from core.assistant.protocol import Decision
from core.assistant.service import Conversations
from core.errors import ApprovalError
from pydantic import ValidationError

from scripts.model_smoke_budget import SmokeBudget, locked

ROOT = Path(__file__).resolve().parents[1]
BUDGET_ID = "d9-cumulative-fee-capped-20261109"
BUDGET_USD = Decimal("1.00")
ROUND_USD = 0.06
JOURNAL = ROOT / "tmp/d9-20261109/model-call-budget.json"


def apply_approved_cap_increase():
    """Apply the authorized addition under the original lock without refunding history."""
    if not JOURNAL.is_file():
        raise RuntimeError("D9 cumulative ledger missing; reconcile history before paid calls")
    with locked(JOURNAL):
        raw = JOURNAL.read_bytes()
        saved = json.loads(raw)
        if saved.get("budget_id") != BUDGET_ID or saved.get("max_calls") is not None:
            raise RuntimeError("Unrecognized D9 cap history")
        reservations = saved["reservations"]
        if [r["call"] for r in reservations] != list(range(1, saved["calls"] + 1)) or sum(
            (Decimal(r["usd"]) for r in reservations), Decimal(0)
        ) != Decimal(saved["reserved_usd"]):
            raise RuntimeError("D9 reservation history mismatch")
        if Decimal(saved["cap_usd"]) == BUDGET_USD:
            return saved
        if Decimal(saved["cap_usd"]) != Decimal("0.75"):
            raise RuntimeError("Unrecognized D9 cap history")
        saved.setdefault("cap_changes", []).append(
            dict(
                time=datetime.now(UTC).isoformat(),
                authorization="user-20261109-d9-add-usd-0.25-total-usd-1.00",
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
        started = time.monotonic()
        record = dict(
            call=saved["calls"],
            time=datetime.now(UTC).isoformat(),
            case_id=os.environ.get("CASEFLOW_D9_CASE"),
            batch=os.environ.get("CASEFLOW_D9_BATCH"),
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
                finish_reason=reply.finish_reason,
                estimated_usd=str(self.cost(reply)) if self.cost(reply) is not None else None,
            )
            try:
                record["public_decision"] = Conversations.safe(json.loads(reply.content))
                Decision.model_validate_json(reply.content)
                record["schema"] = "validated"
            except ValidationError:
                record["schema"] = "invalid"
            except (ValueError, ApprovalError):
                record["public_decision"] = "invalid_json_or_unsafe"
                record["schema"] = "invalid"
            return reply
        except BaseException as exc:
            record.update(status="failed_reserved", error_type=type(exc).__name__)
            raise
        finally:
            record["latency_ms"] = round((time.monotonic() - started) * 1000)
            attempts = JOURNAL.with_suffix(".attempts")
            attempts.mkdir(exist_ok=True)
            with (attempts / f"call-{saved['calls']:05}.json").open("x", encoding="utf-8") as out:
                json.dump(record, out, ensure_ascii=False, indent=2)
                out.flush()
                os.fsync(out.fileno())
