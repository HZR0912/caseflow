"""Shared seat refund capacity rules; never infer seat units from a currency amount."""

from collections import defaultdict
from dataclasses import dataclass

from core.errors import ApprovalError

CONTRADICTION = "procurement_existing_effects_require_original_reconciliation"
REFUND_CLAIMS_SQL = (
    "SELECT id, case_id, order_id, seat_id, units, asset_request_id, stop_receipt_key, state "
    "FROM procurement_seat_refund_claims WHERE tenant=%s AND order_id=ANY(%s) "
    "AND state IN ('reserved','refunded') ORDER BY id"
)


@dataclass(frozen=True)
class RefundState:
    refunded_count: int = 0
    refunded_ids: frozenset[str] = frozenset()
    legacy_frozen: bool = False
    full: bool = False

    @property
    def blocked(self):
        return self.legacy_frozen or self.full


def refund_state(order) -> RefundState:
    """Interpret supplier-owned order facts for both async and sync callers."""
    quantity = order.get("quantity")
    cents = order.get("refunded_cents", 0)
    count = order.get("refunded_seat_count", 0)
    ids = order.get("refunded_seat_ids", [])
    if (
        type(quantity) is not int
        or quantity <= 0
        or type(cents) is not int
        or cents < 0
        or type(count) is not int
        or not 0 <= count <= quantity
        or not isinstance(ids, list)
        or any(not isinstance(seat_id, str) or not seat_id for seat_id in ids)
        or len(set(ids)) != len(ids)
        or len(ids) > count
        or bool(cents) != bool(count)
    ):
        return RefundState(legacy_frozen=True)
    return RefundState(count, frozenset(ids), full=count == quantity)


async def refund_claims(conn, tenant, order_ids):
    """Read authoritative holds; callers making writes must already lock inventory."""
    result = defaultdict(list)
    if order_ids:
        for row in await (await conn.execute(REFUND_CLAIMS_SQL, (tenant, order_ids))).fetchall():
            result[row["order_id"]].append(row)
    return result


def refund_capacity(order, active_ids, claims):
    """Count refund-side deductions against the same stock snapshot as active seats."""
    refund = refund_state(order)
    pending = 0
    refunded_count = 0
    refunded_ids = set()
    seen = set()
    for claim in claims:
        if claim["state"] not in {"refunded", "reserved"}:
            continue
        seat_id = claim["seat_id"]
        key = ("seat", seat_id) if seat_id is not None else ("case", claim["case_id"])
        if key in seen:
            raise ApprovalError(409, CONTRADICTION)
        seen.add(key)
        if claim["state"] == "refunded":
            refunded_count += claim["units"]
            if seat_id is not None:
                refunded_ids.add(seat_id)
        elif seat_id not in active_ids:
            pending += claim["units"]
    if not refund.legacy_frozen and (
        refund.refunded_count != refunded_count
        or refund.refunded_ids != refunded_ids
        or refund.refunded_ids.intersection(active_ids)
    ):
        raise ApprovalError(409, CONTRADICTION)
    return refund, pending


def free_seats(quantity, *, refunded_count, occupied, reserved, pending_refund):
    free = quantity - refunded_count - occupied - reserved - pending_refund
    if free < 0:
        raise ApprovalError(409, CONTRADICTION)
    return free
