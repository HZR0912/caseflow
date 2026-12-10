"""Postgres 事务存储；同租户串行执行，业务状态、幂等收据与操作日志一致落库。

日志与业务的关系（ADR-0004）：
- 成功路径：业务状态 + 幂等收据 + 日志行在同一事务提交，三者要么都在、要么都不在。
- 失败/预演/重放路径：业务变更回滚，但日志行**单独提交**——日志的职责是记录
  "系统收到过这次尝试"，尝试没落地不代表没发生。这是它和业务表唯一的不对称。
- 处理过程中抛出未预期异常：先补一条 outcome=error 的日志再抛出，
  既保留现场，又不掩盖异常本身。
"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Protocol

import psycopg
from psycopg.types.json import Jsonb
from sqlalchemy.engine import make_url

from apps.mockcorp.domain import initial_state
from apps.mockcorp.models import MockSettings


def locked_refund_capacity(conn, tenant, state, order):
    from core.errors import ApprovalError
    from core.procurement.seat_capacity import REFUND_CLAIMS_SQL, refund_capacity
    from psycopg.rows import dict_row

    from apps.mockcorp.domain import BusinessError

    with conn.cursor(row_factory=dict_row) as cursor:
        claims = cursor.execute(REFUND_CLAIMS_SQL, (tenant, [order["id"]])).fetchall()
    active = {
        s["id"] for s in state["seats"].values() if s["order_id"] == order["id"] and s["active"]
    }
    try:
        refund, pending = refund_capacity(order, active, claims)
    except ApprovalError as exc:
        raise BusinessError(exc.status, exc.detail) from exc
    return refund, pending, active, claims


@dataclass
class Reply:
    status: int
    body: dict
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class LogEntry:
    """一次写尝试的日志事实，由业务层填写、存储层负责落库。"""

    operation: str = ""
    actor: str | None = None
    dry_run: bool = False
    replayed: bool = False
    error_code: str | None = None
    result_id: str | None = None


@dataclass
class Outcome:
    reply: Reply
    persist: bool = False
    fingerprint: str = ""
    log: LogEntry = field(default_factory=LogEntry)

    def outcome_of(self) -> str:
        # 未预期异常走 error；其余按状态码分。这个分支必须显式写出来：
        # 最初只有三个返回值，处理器抛异常时落库的是 rejected，而单测替身
        # MemoryStore 手写硬编码了 "error"，两者不一致导致生产代码的 bug 被掩盖。
        if self.reply.status >= 500 and self.log.error_code in (None, "internal_error"):
            return "error"
        if self.log.replayed:
            return "committed" if self.persist or self.reply.status < 400 else "rejected"
        if 200 <= self.reply.status < 300:
            return "dry_run" if self.log.dry_run else "committed"
        return "rejected"


Transaction = Callable[[dict, dict | None], Outcome]


class Store(Protocol):
    def transact(
        self,
        tenant: str,
        key: str | None,
        handler: Transaction,
        *,
        operation: str = "",
        actor: str | None = None,
        source_key: str | None = None,
    ) -> Reply: ...
    def snapshot(self, tenant: str) -> dict: ...
    def oplog(self, tenant: str, after_id: int = 0, limit: int = 100) -> dict: ...
    def health(self) -> None: ...


class PostgresStore:
    def __init__(self, database_url: str, settings: MockSettings, *, pool=None):
        self.url = (
            make_url(database_url)
            .set(drivername="postgresql")
            .render_as_string(hide_password=False)
        )
        self.settings = settings
        self.pool = pool

    def _connect(self):
        # The app/evaluation owns the pool. One-shot scripts may use a direct connection.
        if self.pool is not None:
            return self.pool.connection()
        return psycopg.connect(self.url, connect_timeout=5)

    def health(self) -> None:
        with self._connect() as conn:
            conn.execute("SELECT 1 FROM mockcorp_state LIMIT 1")
            conn.execute("SELECT 1 FROM mockcorp_receipts LIMIT 1")
            conn.execute("SELECT 1 FROM mockcorp_oplog LIMIT 1")

    def reconciliation_evidence(self, tenant, targets):
        from core.tools.compensation import compensation_key

        from apps.mockcorp.reconciliation import receipt_evidence

        with self._connect() as conn:
            # Writes take FOR UPDATE on the same tenant row. Keep its SHARE lock
            # until all receipts and affected state have been inspected together.
            row = conn.execute(
                "SELECT state FROM mockcorp_state WHERE tenant=%s FOR SHARE", (tenant,)
            ).fetchone()
            state = row[0] if row else initial_state(self.settings)
            keys = [key for t in targets for key in (t.key, compensation_key(t.key))]
            rows = conn.execute(
                "SELECT key,fingerprint,status_code,response FROM mockcorp_receipts "
                "WHERE tenant=%s AND key=ANY(%s)",
                (tenant, keys),
            ).fetchall()
            receipts = {r[0]: {"fingerprint": r[1], "status": r[2], "body": r[3]} for r in rows}
            ledger_rows = conn.execute(
                "SELECT idempotency_key,entry_type,operation,order_id,amount_cents,"
                "balance_after_cents FROM mockcorp_ledger WHERE tenant=%s "
                "AND idempotency_key=ANY(%s)",
                (tenant, keys),
            ).fetchall()
            ledger = {
                r[0]: dict(
                    zip(
                        (
                            "entry_type",
                            "operation",
                            "order_id",
                            "amount_cents",
                            "balance_after_cents",
                        ),
                        r[1:],
                        strict=True,
                    )
                )
                for r in ledger_rows
            }
            return [receipt_evidence(state, receipts, target, ledger=ledger) for target in targets]

    def snapshot(self, tenant: str) -> dict:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT state FROM mockcorp_state WHERE tenant = %s", (tenant,)
            ).fetchone()
            return row[0] if row else initial_state(self.settings)

    def oplog(self, tenant: str, after_id: int = 0, limit: int = 100) -> dict:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, operation, actor, dry_run, replayed, status_code, outcome, "
                "error_code, result_id, idempotency_key, created_at "
                "FROM mockcorp_oplog WHERE tenant = %s AND id > %s ORDER BY id LIMIT %s",
                (tenant, after_id, limit + 1),
            ).fetchall()
        items = [
            dict(
                zip(
                    (
                        "id",
                        "operation",
                        "actor",
                        "dry_run",
                        "replayed",
                        "status_code",
                        "outcome",
                        "error_code",
                        "result_id",
                        "idempotency_key",
                        "created_at",
                    ),
                    row,
                    strict=True,
                )
            )
            for row in rows[:limit]
        ]
        return {
            "items": [jsonable(item) for item in items],
            "next_after_id": items[-1]["id"] if len(rows) > limit else None,
        }

    def ledger(self, tenant: str, after_id: int = 0, limit: int = 100) -> dict:
        """Append-only journal plus the reconciliation facts derived from it."""
        # Initialize a truthful opening balance even for tenants that only read.
        with self._connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,24))", (tenant,))
            conn.execute(
                "INSERT INTO mockcorp_state(tenant,state) VALUES(%s,%s) ON CONFLICT DO NOTHING",
                (tenant, Jsonb(initial_state(self.settings))),
            )
            conn.execute(
                "INSERT INTO mockcorp_ledger(tenant,entry_type,operation,amount_cents,"
                "balance_after_cents) SELECT tenant,'opening','account_initialization',"
                "(state->>'balance_cents')::bigint,(state->>'balance_cents')::bigint "
                "FROM mockcorp_state WHERE tenant=%s AND NOT EXISTS "
                "(SELECT 1 FROM mockcorp_ledger WHERE tenant=%s)",
                (tenant, tenant),
            )
            # The same supplier lock gives rows, totals and balance one committed view.
            rows = conn.execute(
                "SELECT id, entry_type, order_id, operation, amount_cents, "
                "balance_after_cents, idempotency_key, created_at "
                "FROM mockcorp_ledger WHERE tenant = %s AND id > %s ORDER BY id LIMIT %s",
                (tenant, after_id, limit + 1),
            ).fetchall()
            totals = conn.execute(
                "SELECT COALESCE(SUM(amount_cents),0), COUNT(*), "
                "COALESCE((SELECT balance_after_cents FROM mockcorp_ledger "
                "WHERE tenant=%s ORDER BY id DESC LIMIT 1),0) FROM mockcorp_ledger WHERE tenant=%s",
                (tenant, tenant),
            ).fetchone()
            state = conn.execute(
                "SELECT state->'balance_cents' FROM mockcorp_state WHERE tenant=%s", (tenant,)
            ).fetchone()
        items = [
            dict(
                zip(
                    (
                        "id",
                        "entry_type",
                        "order_id",
                        "operation",
                        "amount_cents",
                        "balance_after_cents",
                        "idempotency_key",
                        "created_at",
                    ),
                    row,
                    strict=True,
                )
            )
            for row in rows[:limit]
        ]
        return {
            "items": [jsonable(item) for item in items],
            "next_after_id": items[-1]["id"] if len(rows) > limit else None,
            # Derived, never stored separately: the UI must not be able to show a
            # balance that no journal row supports.
            "journal_total_cents": int(totals[0]),
            "entry_count": int(totals[1]),
            "state_balance_cents": int(state[0]) if state else None,
        }

    def _write_log(
        self,
        conn,
        tenant: str,
        key: str | None,
        outcome: Outcome,
        *,
        operation: str = "",
        actor: str | None = None,
    ) -> None:
        log = outcome.log
        conn.execute(
            "INSERT INTO mockcorp_oplog (tenant, operation, actor, dry_run, replayed, "
            "status_code, outcome, error_code, result_id, fingerprint, idempotency_key) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                tenant,
                log.operation or operation,
                log.actor if log.actor is not None else actor,
                log.dry_run,
                log.replayed,
                outcome.reply.status,
                outcome.outcome_of(),
                log.error_code,
                log.result_id,
                outcome.fingerprint or None,
                key,
            ),
        )

    def _write_ledger(self, conn, tenant: str, key: str | None, diff: list) -> None:
        """Append journal rows for the money movements already listed in the diff.

        Rows are written in the same transaction as the state and the receipt, so a
        rolled-back attempt leaves no entry and a replayed call cannot append twice
        (the receipt short-circuits before `apply` runs again).
        """
        for change in diff:
            if change.get("collection") != "ledger":
                continue
            entry = change["entry"]
            conn.execute(
                "INSERT INTO mockcorp_ledger "
                "(tenant, entry_type, order_id, operation, amount_cents, "
                "balance_after_cents, idempotency_key) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (
                    tenant,
                    entry["entry_type"],
                    entry["order_id"],
                    entry["operation"],
                    entry["amount_cents"],
                    entry["balance_after_cents"],
                    key,
                ),
            )

    def transact(
        self,
        tenant: str,
        key: str | None,
        handler: Transaction,
        *,
        operation: str = "",
        actor: str | None = None,
        source_key: str | None = None,
        transaction_context: bool = False,
    ) -> Reply:
        with self._connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,24))", (tenant,))
            # 即使租户首次出现，也由唯一键冲突等待和行锁保护并发初始化。
            conn.execute(
                "INSERT INTO mockcorp_state (tenant, state) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (tenant, Jsonb(initial_state(self.settings))),
            )
            # Every tenant's journal starts from a stated opening balance, so the
            # sum of rows equals the state balance from the first movement onward.
            conn.execute(
                "INSERT INTO mockcorp_ledger "
                "(tenant, entry_type, operation, amount_cents, balance_after_cents) "
                "SELECT %s, 'opening', 'opening_balance', (state->>'balance_cents')::int, "
                "(state->>'balance_cents')::int FROM mockcorp_state WHERE tenant=%s "
                "ON CONFLICT DO NOTHING",
                (tenant, tenant),
            )
            state = conn.execute(
                "SELECT state FROM mockcorp_state WHERE tenant = %s FOR UPDATE", (tenant,)
            ).fetchone()[0]
            original_state = deepcopy(state)
            receipt = None
            if key is not None:
                row = conn.execute(
                    "SELECT fingerprint, status_code, response FROM mockcorp_receipts "
                    "WHERE tenant = %s AND key = %s",
                    (tenant, key),
                ).fetchone()
                if row:
                    receipt = {"fingerprint": row[0], "status": row[1], "body": row[2]}
            try:
                if source_key is not None:
                    source = conn.execute(
                        "SELECT response FROM mockcorp_receipts WHERE tenant=%s AND key=%s",
                        (tenant, source_key),
                    ).fetchone()
                    args = (state, receipt, source[0] if source else None)
                    outcome = handler(*args, conn) if transaction_context else handler(*args)
                elif transaction_context:
                    outcome = handler(state, receipt, conn)
                else:
                    outcome = handler(state, receipt)
            except Exception:
                # 未预期异常：业务回滚，但留下一条 error 日志再抛出。
                entry = Outcome(
                    reply=Reply(500, {}),
                    log=LogEntry(operation=operation, actor=actor, error_code="internal_error"),
                )
                conn.rollback()
                self._write_log(conn, tenant, key, entry, operation=operation, actor=actor)
                conn.commit()
                raise
            if outcome.persist:
                from apps.mockcorp.asset_invariants import check_owner_changes
                from apps.mockcorp.domain import BusinessError
                from apps.mockcorp.service import error_reply

                try:
                    check_owner_changes(conn, tenant, original_state, state)
                    from core.access_lifecycle.provider import guard_changes

                    guard_changes(conn, tenant, original_state, state)
                except BusinessError as exc:
                    conn.rollback()
                    rejected = Outcome(
                        error_reply(exc.status, exc.code), log=LogEntry(error_code=exc.code)
                    )
                    self._write_log(conn, tenant, key, rejected, operation=operation, actor=actor)
                    conn.commit()
                    return rejected.reply
                assert key is not None
                self._write_ledger(conn, tenant, key, outcome.reply.body.get("diff") or [])
                conn.execute(
                    "UPDATE mockcorp_state SET state = %s WHERE tenant = %s", (Jsonb(state), tenant)
                )
                conn.execute(
                    "INSERT INTO mockcorp_receipts "
                    "(tenant, key, fingerprint, status_code, response) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (
                        tenant,
                        key,
                        outcome.fingerprint,
                        outcome.reply.status,
                        Jsonb(outcome.reply.body),
                    ),
                )
                self._write_log(conn, tenant, key, outcome, operation=operation, actor=actor)
                # 由上下文管理器提交：业务、收据、日志、账务分录同生共死。
            else:
                # dry-run、业务错误、瞬态故障以及重放都不改业务状态，
                # 但日志要独立提交——记录的是"尝试发生过"。
                conn.rollback()
                self._write_log(conn, tenant, key, outcome, operation=operation, actor=actor)
                conn.commit()
            return outcome.reply


def jsonable(value):
    """created_at 等类型转成可 JSON 序列化的形式（供 HTTP 层直接返回）。"""
    from datetime import date, datetime

    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value
