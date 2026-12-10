"""Atomic budget ledger for paid procurement acceptance runs."""

from __future__ import annotations

import json
import os
import threading
from decimal import ROUND_UP, Decimal, InvalidOperation
from pathlib import Path

from core.errors import ApprovalError

from scripts.model_smoke_budget import locked

DEFAULT_PATH = (
    Path(__file__).resolve().parents[1] / "tmp/procurement_v2_live_acceptance/budget.json"
)
BUDGET_ID = "procurement-v2-live-acceptance"
MAX_CALLS = 2000
MAX_USD = Decimal("40.00")
EXTENSION_PATH = DEFAULT_PATH.with_name("budget_phase2_ext.json")
EXTENSION_BUDGET_ID = "procurement-v2-phase2-ext"
EXTENSION_MAX_CALLS = 2000
EXTENSION_MAX_USD = Decimal("40.00")
EXTENSION_MIN_USD = Decimal("0.008")


def _rollback_live_path(root):
    path = root / "tmp/sol_swarm_plan/live_llm_budget.json"
    suffix = tuple(part.casefold() for part in root.parts[-3:])
    if suffix == ("tmp", "sol_swarm_plan", "verify_copy"):
        path = root.parent / path.name
    return path


ROLLBACK_LIVE_PATH = _rollback_live_path(Path(__file__).resolve().parents[1])
ROLLBACK_LIVE_BUDGET_ID = "rollback-aftercare-live-llm-v1"
ROLLBACK_LIVE_MAX_CALLS = 2000
ROLLBACK_LIVE_CAP_USD = Decimal("50.00")
MIN_USD = Decimal("0.008")


def _path(path=None):
    requested = Path(path) if path is not None else DEFAULT_PATH
    path = requested.resolve() if path is not None else DEFAULT_PATH
    if path.name.casefold().startswith("formal"):
        raise ApprovalError(409, "live_budget_formal_path_forbidden")
    if path != EXTENSION_PATH and (
        requested.name.casefold() == EXTENSION_PATH.name.casefold()
        or path.name.casefold() == EXTENSION_PATH.name.casefold()
        or path.with_suffix(".lock") == EXTENSION_PATH.with_suffix(".lock")
    ):
        raise ApprovalError(409, "live_budget_extension_path_forbidden")
    if path != ROLLBACK_LIVE_PATH and (
        requested.name.casefold() == ROLLBACK_LIVE_PATH.name.casefold()
        or path.name.casefold() == ROLLBACK_LIVE_PATH.name.casefold()
        or path.with_suffix(".lock") == ROLLBACK_LIVE_PATH.with_suffix(".lock")
    ):
        raise ApprovalError(409, "live_budget_rollback_path_forbidden")
    return path


def _profile(path):
    if path == ROLLBACK_LIVE_PATH:
        return ROLLBACK_LIVE_BUDGET_ID, ROLLBACK_LIVE_MAX_CALLS, ROLLBACK_LIVE_CAP_USD
    if path == EXTENSION_PATH:
        return EXTENSION_BUDGET_ID, EXTENSION_MAX_CALLS, EXTENSION_MAX_USD
    return BUDGET_ID, MAX_CALLS, MAX_USD


def _initial(path):
    budget_id, max_calls, cap_usd = _profile(path)
    return {
        "budget_id": budget_id,
        "cap_usd": str(cap_usd),
        "max_calls": max_calls,
        "calls": 0,
        "reserved_usd": "0",
        "launch_claimed": True,
        "reservations": [],
    }


def _load(path):
    if not path.exists():
        return _initial(path)
    budget_id, max_calls, cap_usd = _profile(path)
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        cap = Decimal(saved["cap_usd"])
        reserved = Decimal(saved["reserved_usd"])
        calls = saved["calls"]
        reservations = saved["reservations"]
    except (OSError, ValueError, KeyError, TypeError, InvalidOperation):
        raise ApprovalError(409, "live_budget_invalid") from None
    legacy_rollback = path == ROLLBACK_LIVE_PATH and saved.get("max_calls") is None
    if (
        saved.get("budget_id") != budget_id
        or cap != cap_usd
        or (saved.get("max_calls") != max_calls and not legacy_rollback)
    ):
        raise ApprovalError(409, "live_budget_configuration_changed")
    if (
        type(calls) is not int
        or not 0 <= calls <= max_calls
        or not reserved.is_finite()
        or not 0 <= reserved <= cap_usd
        or (path == EXTENSION_PATH and reserved < calls * EXTENSION_MIN_USD)
        or not isinstance(reservations, list)
        or len(reservations) != calls
    ):
        raise ApprovalError(409, "live_budget_invalid")
    if path == ROLLBACK_LIVE_PATH:
        try:
            amounts = [Decimal(entry["usd"]) for entry in reservations]
            valid = (
                all(
                    type(entry["call"]) is int
                    and entry["call"] == seq
                    and amount.is_finite()
                    and MIN_USD <= amount <= cap_usd
                    for seq, (entry, amount) in enumerate(
                        zip(reservations, amounts, strict=True), 1
                    )
                )
                and sum(amounts, Decimal(0)) == reserved
            )
        except (KeyError, ValueError, TypeError, InvalidOperation):
            valid = False
        if not valid:
            raise ApprovalError(409, "live_budget_invalid")
        saved["max_calls"] = max_calls
    return saved


_THREAD_LOCK = threading.Lock()


def _write(path, saved):
    temporary = path.with_suffix(".new")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(saved, handle, ensure_ascii=False, separators=(",", ":"))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def reserve_live_call(path, amount, *, label="live-call"):
    """Atomically reserve one call and its estimated USD cost; pass None for the default path."""
    path = _path(path)
    _, max_calls, cap_usd = _profile(path)
    try:
        amount = Decimal(str(amount))
    except InvalidOperation:
        raise ApprovalError(409, "live_budget_reservation_invalid") from None
    if not amount.is_finite() or amount < 0:
        raise ApprovalError(409, "live_budget_reservation_invalid")
    if path == EXTENSION_PATH:
        amount = max(amount, EXTENSION_MIN_USD)
    if path == ROLLBACK_LIVE_PATH:
        amount = max(amount, MIN_USD)
        if (
            not isinstance(label, str)
            or len(label) != 32
            or any(c not in "0123456789abcdef" for c in label)
        ):
            raise ApprovalError(409, "live_budget_reservation_invalid")
    if amount > cap_usd:
        raise ApprovalError(409, "live_budget_exhausted")
    # Round upward to avoid understating costs at the precision boundary.
    amount = amount.quantize(Decimal("0.00000001"), rounding=ROUND_UP).normalize()
    with _THREAD_LOCK, locked(path):
        saved = _load(path)
        reserved = Decimal(saved["reserved_usd"]) + amount
        if saved["calls"] >= max_calls or reserved > cap_usd:
            raise ApprovalError(409, "live_budget_exhausted")
        saved["calls"] += 1
        saved["reserved_usd"] = format(reserved, "f")
        saved["reservations"].append(
            {"call": saved["calls"], "usd": format(amount, "f"), "label": str(label)}
        )
        _write(path, saved)
        return saved


def read_live_budget(path=None):
    """Read the live ledger without creating it."""
    path = _path(path)
    if not path.exists():
        return _initial(path)
    with _THREAD_LOCK, locked(path):
        return _load(path)


def guard_live_product(path=None):
    """Meter ConfiguredModel calls using the shared live ledger."""
    from core.assistant.model import ConfiguredModel

    complete = ConfiguredModel.complete

    async def guarded(self, context):
        reserve_live_call(path, self.reservation(context), label="sut-product")
        return await complete(self, context)

    ConfiguredModel.complete = guarded
