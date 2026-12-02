"""One paid acceptance ledger for both the product and the independent employee."""

from decimal import ROUND_UP, Decimal
from pathlib import Path

from core.errors import ApprovalError

from scripts.model_smoke_budget import SmokeBudget


def journal(path):
    if Path(path).name == "formal-v5-budget.json":
        return SmokeBudget(path, "procurement-formal-v5", "1.50", calls=150)
    if Path(path).name == "formal-v4-budget.json":
        return SmokeBudget(path, "procurement-formal-v4", "1.50", calls=150)
    if Path(path).name == "formal-v3-budget.json":
        return SmokeBudget(path, "procurement-formal-v3", "0.80", calls=90)
    return SmokeBudget(path, "procurement-formal-v2", "0.50", calls=60)


def reserve(path, amount):
    # A zero-priced configured transport still consumes one call and a structural reserve.
    amount = max(Decimal("0.008"), Decimal(str(amount)))
    if not amount.is_finite() or amount > Decimal("0.06"):
        raise ApprovalError(409, "formal_round_reservation_exceeded")
    journal(path).update(amount=amount.quantize(Decimal("0.00000001"), rounding=ROUND_UP))


def guard_product(path):
    from core.assistant.model import ConfiguredModel

    complete = ConfiguredModel.complete

    async def guarded(self, context):
        reserve(path, self.reservation(context))
        return await complete(self, context)

    ConfiguredModel.complete = guarded
