"""Versioned thresholds: preserve submission history and recheck current rules (ADR 0036)."""

from __future__ import annotations

from datetime import UTC, datetime

from core.errors import ApprovalError
from core.graph.contracts import StrictModel
from pydantic import Field

DEFAULT_THRESHOLD_CENTS = 500_000
DEFAULT_POLICY_VERSION = "procurement-threshold@default-500000-v1"


class ThresholdSnapshot(StrictModel):
    """The rule version a single request was routed under. Never recomputed."""

    policy_version: str = Field(min_length=1, max_length=64)
    threshold_cents: int = Field(strict=True, ge=0)
    high_amount: bool
    evaluated_at: str = Field(min_length=1)

    @classmethod
    def build(cls, policy_version: str, threshold_cents: int, total_cents: int):
        return cls(
            policy_version=policy_version,
            threshold_cents=threshold_cents,
            high_amount=total_cents >= threshold_cents,
            evaluated_at=datetime.now(UTC).isoformat(),
        )


async def current_threshold(conn, tenant: str, *, now: datetime | None = None) -> tuple[int, str]:
    """Effective threshold at `now`, with the version that produced it.

    Absence of a row is a real state (fresh tenant) and means the documented default,
    not "unconfigured". The default is versioned so an approval can always point at
    the rule it used.
    """
    row = await (
        await conn.execute(
            "SELECT version, threshold_cents FROM procurement_policy_versions "
            "WHERE tenant=%s AND effective_from <= %s ORDER BY effective_from DESC, version DESC "
            "LIMIT 1",
            (tenant, now or datetime.now(UTC)),
        )
    ).fetchone()
    if not row:
        return DEFAULT_THRESHOLD_CENTS, DEFAULT_POLICY_VERSION
    return int(row["threshold_cents"]), f"procurement-threshold@{row['version']}"


async def publish_threshold(
    conn,
    tenant: str,
    *,
    threshold_cents: int,
    reason: str,
    actor: str,
    effective_from: datetime | None = None,
) -> dict:
    """Append a new version. Versions are immutable; there is no update path."""
    if threshold_cents < 0:
        raise ApprovalError(422, "procurement_threshold_invalid")
    reason = (reason or "").strip()
    if not reason:
        raise ApprovalError(422, "procurement_threshold_reason_required")
    start = effective_from or datetime.now(UTC)
    if start.tzinfo is None:
        raise ApprovalError(422, "procurement_threshold_timezone_required")
    if effective_from is not None and start < datetime.now(UTC):
        raise ApprovalError(422, "procurement_threshold_past_effective_time")
    # Serialize version allocation per tenant so two writers cannot pick the same one.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
        ("procurement-threshold:" + tenant,),
    )
    row = await (
        await conn.execute(
            "SELECT COALESCE(MAX(version),0) AS version FROM procurement_policy_versions "
            "WHERE tenant=%s",
            (tenant,),
        )
    ).fetchone()
    version = int(row["version"]) + 1
    await conn.execute(
        "INSERT INTO procurement_policy_versions "
        "(tenant, version, threshold_cents, effective_from, created_by, reason) "
        "VALUES (%s,%s,%s,%s,%s,%s)",
        (tenant, version, threshold_cents, start, actor, reason),
    )
    return {
        "version": version,
        "policy_version": f"procurement-threshold@{version}",
        "threshold_cents": threshold_cents,
        "effective_from": start.isoformat(),
        "created_by": actor,
        "reason": reason,
    }


async def history(conn, tenant: str) -> list[dict]:
    rows = await (
        await conn.execute(
            "SELECT version, threshold_cents, effective_from, created_by, reason, created_at "
            "FROM procurement_policy_versions WHERE tenant=%s "
            "ORDER BY version DESC LIMIT 100",
            (tenant,),
        )
    ).fetchall()
    return [
        {
            "version": row["version"],
            "policy_version": f"procurement-threshold@{row['version']}",
            "threshold_cents": row["threshold_cents"],
            "effective_from": row["effective_from"].isoformat(),
            "created_by": row["created_by"],
            "reason": row["reason"],
            "created_at": row["created_at"].isoformat(),
        }
        for row in rows
    ] + [
        {
            "version": None,
            "policy_version": DEFAULT_POLICY_VERSION,
            "threshold_cents": DEFAULT_THRESHOLD_CENTS,
            "effective_from": None,
            "created_by": "system:default",
            "reason": "初始默认规则；历史 @1 以原申请快照解释",
            "created_at": None,
        }
    ]
