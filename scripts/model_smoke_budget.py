"""Local smoke journal outside ephemeral PostgreSQL; reservations never refunded."""

import json
import os
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

from core.errors import ApprovalError


@contextmanager
def locked(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+b") as handle:
        handle.seek(0, 2)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


class SmokeBudget:
    """Append-only fee ledger. ``calls=None`` drops the call cap but never the fee cap."""

    def __init__(self, path, budget_id, cap, calls=6):
        self.path, self.budget_id = Path(path), budget_id
        self.cap, self.calls = Decimal(str(cap)), calls

    def update(self, *, claim=False, amount=None):
        with locked(self.path):
            if self.path.exists():
                saved = json.loads(self.path.read_text(encoding="utf-8"))
            else:
                saved = {
                    "budget_id": self.budget_id,
                    "cap_usd": str(self.cap),
                    "max_calls": self.calls,
                    "calls": 0,
                    "reserved_usd": "0",
                    "launch_claimed": False,
                    "reservations": [],
                }
            if (
                saved["budget_id"] != self.budget_id
                or Decimal(saved["cap_usd"]) != self.cap
                or saved["max_calls"] != self.calls
            ):
                raise ApprovalError(409, "smoke_budget_configuration_changed")
            if claim:
                # A call-capped batch is single-launch; a fee-capped group may resume
                # after a restart, but every reservation still accumulates in this file.
                if saved["launch_claimed"] and self.calls is not None:
                    raise ApprovalError(409, "smoke_batch_already_launched_reconcile_journal")
                saved["launch_claimed"] = True
            if amount is not None:
                amount = Decimal(str(amount))
                if not amount.is_finite() or amount < 0:
                    raise ApprovalError(409, "smoke_reservation_invalid")
                if (
                    not saved["launch_claimed"]
                    or (self.calls is not None and saved["calls"] >= self.calls)
                    or Decimal(saved["reserved_usd"]) + amount > self.cap
                ):
                    raise ApprovalError(409, "smoke_budget_exhausted")
                saved["calls"] += 1
                saved["reserved_usd"] = str(Decimal(saved["reserved_usd"]) + amount)
                saved["reservations"].append({"call": saved["calls"], "usd": str(amount)})
            temporary = self.path.with_suffix(".new")
            with temporary.open("w", encoding="utf-8") as handle:
                json.dump(saved, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            return saved
