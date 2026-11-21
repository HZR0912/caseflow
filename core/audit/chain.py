"""链式审计：按租户单调追加，可程序化校验未被篡改。

写入点只放在审批生命周期的关键转移上（提交 / 决定 / 开工 / 人工结案），
不追求"记录一切"——审计的价值在于关键决定有据可查，而不是日志刷量。

三条纪律（ADR-0019）：
1. **每次追加在自己的数据库事务里完成。** 事务内取链头、插行、提交；
   调用方把对应的业务写入放进同一个事务块，二者要么同时存在、要么都不存在。
   图 checkpoint 的推进留在事务之外，它可重入、崩溃后可修复。
2. **链头串行用事务级 advisory lock**（`pg_advisory_xact_lock`），提交即释放；
   会话级锁只服务于"同一申请不许并发执行"，两者语义不同，不混用。
   **`id` 也在拿到锁之后分配**：默认序列在取锁之前就发号，两个并发追加可能
   先拿号后提交，导致"按 id 排序"与"按链顺序"不一致，`verify()` 会误报断裂。
   因此 id 在租户维度内单调递增（回滚会留空号，但不影响链的顺序）。
3. **payload 只放可公开的摘要。** 员工姓名、原始提示词、执行参数一律不进来。
   哈希正文绑定 tenant 与 request_id，避免不同租户相同内容撞上全局唯一索引。

这不是防篡改存储：拥有数据库写权限的人可以整体重算整条链。链只能发现
"有人改了某条 payload 或删了中间行"。
"""

from __future__ import annotations

import hashlib
import json

from psycopg.types.json import Jsonb

from core.graph.approval_service import ApprovalError

GENESIS = ""
VERSION = 2


def canonical(payload: dict) -> str:
    """规范化 JSON：键排序、紧凑分隔、UTF-8 不转义。两端必须用同一实现。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def body(tenant: str, request_id: str | None, actor: str, action: str, payload: dict) -> dict:
    """v2 哈希正文：租户与请求身份进入摘要，避免跨租户同内容去重冲突。"""
    return {
        "v": VERSION,
        "tenant": tenant,
        "request_id": request_id,
        "action": action,
        "actor": actor,
        "payload": payload,
    }


def legacy_body(actor: str, action: str, payload: dict) -> dict:
    """0011 早期写入行的正文。只用于校验历史行，不再用于新写入。"""
    return {"action": action, "actor": actor, "payload": payload}


def entry_hash(prev_hash: str | None, payload: dict) -> str:
    return hashlib.sha256(((prev_hash or GENESIS) + canonical(payload)).encode()).hexdigest()


class AuditChain:
    def __init__(self, approvals):
        self.approvals = approvals

    async def append(
        self, conn, tenant: str, actor: str, action: str, payload: dict, request_id=None
    ):
        """追加一条，返回 entry_hash。

        调用方有两个选择，二者安全语义不同：
        - 已开业务事务：本方法在事务内开 savepoint，随业务事务一起提交/回滚；
        - 未开事务：本方法自己开一个事务，只保证本条追加是原子的。
        业务写入与审计必须在同一个事务里，见 `create`/`decide`/`execute` 的用法。
        """
        async with conn.transaction():
            # 事务级锁：提交或回滚时自动释放，不依赖归还连接前解锁。
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"audit:{tenant}",))
            row = await (
                await conn.execute(
                    "SELECT entry_hash FROM audit_events WHERE tenant=%s ORDER BY id DESC LIMIT 1",
                    (tenant,),
                )
            ).fetchone()
            prev = row["entry_hash"] if row else None
            digest = entry_hash(prev, body(tenant, request_id, actor, action, payload))
            # 取锁之后再发号。默认 autoincrement 会在 INSERT 时发号，而并发事务
            # 可能先拿号后提交，使 id 顺序与链顺序不一致。显式在锁内取号，
            # 保证"按 id 升序"就是"按链顺序"，verify 的线性扫描因此成立。
            sequence = await (
                await conn.execute(
                    "SELECT nextval(pg_get_serial_sequence('audit_events','id')) AS id"
                )
            ).fetchone()
            await conn.execute(
                "INSERT INTO audit_events"
                "(id,tenant,request_id,actor,action,payload,prev_hash,entry_hash) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    sequence["id"],
                    tenant,
                    request_id,
                    actor,
                    action,
                    Jsonb(payload),
                    prev,
                    digest,
                ),
            )
            return digest

    async def chain(self, subject, request_id: str | None = None) -> list[dict]:
        async with self.approvals.session() as (conn, _):
            if request_id:
                # 能看见这条链的前提是能看见这份申请，沿用同一套可读性判断。
                row = await self.approvals.row(conn, request_id, subject)
                await self.approvals.readable(row, subject, conn=conn)
                cursor = await conn.execute(
                    "SELECT * FROM audit_events WHERE tenant=%s AND request_id=%s ORDER BY id",
                    (subject.tenant, request_id),
                )
            else:
                await self.approvals.require(subject, "approval.read")
                cursor = await conn.execute(
                    "SELECT * FROM audit_events WHERE tenant=%s ORDER BY id DESC",
                    (subject.tenant,),
                )
                rows = await cursor.fetchall()
                if subject.has_role("admin"):
                    return [self.view(r) for r in rows[:200]]
                visible_ids = await self.approvals.readable_request_ids(subject)
                return [self.view(r) for r in rows if r["request_id"] in visible_ids][:200]
            return [self.view(r) for r in await cursor.fetchall()]

    @staticmethod
    def view(row) -> dict:
        return {
            "id": row["id"],
            "tenant": row["tenant"],
            "request_id": row["request_id"],
            "actor": row["actor"],
            "action": row["action"],
            "payload": row["payload"],
            "prev_hash": row["prev_hash"],
            "entry_hash": row["entry_hash"],
            "created_at": row["created_at"].isoformat(),
        }

    @staticmethod
    def matches(row) -> bool:
        """兼容 v2 与 v1 正文：先按新正文，再尝试早期正文。"""
        prev = row["prev_hash"]
        payload = row["payload"] or {}
        candidates = [
            body(row["tenant"], row["request_id"], row["actor"], row["action"], payload),
            legacy_body(row["actor"], row["action"], payload),
        ]
        return any(entry_hash(prev, candidate) == row["entry_hash"] for candidate in candidates)

    async def verify(self, subject) -> dict:
        """校验本租户整条链：重新计算每个 entry_hash，并检查 prev 指针连续。"""
        await self.approvals.require(subject, "approval.read")
        async with self.approvals.session() as (conn, _):
            cursor = await conn.execute(
                "SELECT * FROM audit_events WHERE tenant=%s ORDER BY id",
                (subject.tenant,),
            )
            rows = await cursor.fetchall()
        prev: str | None = None
        for index, row in enumerate(rows):
            if row["prev_hash"] != prev:
                return {
                    "valid": False,
                    "checked": index,
                    "total": len(rows),
                    "broken_at": row["id"],
                    "reason": "prev_hash_discontinuity",
                }
            if not self.matches(row):
                return {
                    "valid": False,
                    "checked": index,
                    "total": len(rows),
                    "broken_at": row["id"],
                    "reason": "entry_hash_mismatch",
                }
            prev = row["entry_hash"]
        return {"valid": True, "checked": len(rows), "total": len(rows), "head": prev}

    @staticmethod
    def require_chain(subject):
        if not subject.has_role("admin", "security_admin"):
            raise ApprovalError(403, "audit_verify_requires_admin")
