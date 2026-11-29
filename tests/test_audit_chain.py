"""链式审计：纯函数用单测，写入语义在真实 PostgreSQL 上验证。

P0 之前这里全是"只认几条 SQL 的假连接"，它能证明哈希拼接的算术，
但证明不了三件真正会出错的事：并发追加是否串行、业务写入与审计是否同事务、
跨租户相同内容会不会撞上全局唯一索引。假连接对这三件事一律照单全收，
所以它们在假连接上永远是绿的。ADR-0019 之后，这三件事都由本文件的 integration
用例对着真实数据库验证；假连接版本已删除，不再制造"通过"的错觉。
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from itertools import pairwise
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio
from core.audit.chain import AuditChain, body, canonical, entry_hash, legacy_body
from core.graph.approval import ApprovalDecision
from core.graph.approval_service import ApprovalError, ApprovalService
from core.graph.onboarding import PlanningRequest
from core.policy.opa_client import PolicySubject
from psycopg.types.json import Jsonb

from tests.test_approval_integration import ApprovalPolicy
from tests.test_planning import TEXT, TODAY, invoke

# ---------------------------------------------------------------------------
# 纯函数：不连数据库
# ---------------------------------------------------------------------------


def test_canonical_is_stable_and_order_insensitive():
    assert canonical({"b": 1, "a": "中"}) == '{"a":"中","b":1}'
    assert entry_hash(None, {"a": 1}) == entry_hash(None, {"a": 1})
    assert entry_hash(None, {"a": 1}) != entry_hash("x", {"a": 1})


def test_v2_body_binds_tenant_and_request():
    """跨租户相同内容必须得到不同摘要，否则撞全局唯一 entry_hash。"""
    a = body("acme", "r1", "user:u1", "approval.submit", {"i": 1})
    b = body("other", "r1", "user:u1", "approval.submit", {"i": 1})
    assert canonical(a) != canonical(b)
    assert entry_hash(None, a) != entry_hash(None, b)
    # 同一租户、同一请求、同一载荷：仍然稳定（重试可复算）
    same = body("acme", "r1", "user:u1", "approval.submit", {"i": 1})
    assert entry_hash(None, a) == entry_hash(None, same)
    # request_id 也进入摘要：同租户不同申请的相同动作不共享摘要
    other_request = body("acme", "r2", "user:u1", "approval.submit", {"i": 1})
    assert entry_hash(None, a) != entry_hash(None, other_request)


def test_legacy_body_differs_from_v2():
    """v1 正文不含租户，正是它会跨租户相撞；保留只为校验历史行。"""
    v1 = legacy_body("user:u1", "approval.submit", {"i": 1})
    v2 = body("acme", None, "user:u1", "approval.submit", {"i": 1})
    assert canonical(v1) != canonical(v2)


# ---------------------------------------------------------------------------
# 真实 PostgreSQL
# ---------------------------------------------------------------------------

pytestmark_db = pytest.mark.integration


def cleanup(url, *tenants):
    with psycopg.connect(url) as conn:
        for tenant in tenants:
            ids = [
                row[0]
                for row in conn.execute(
                    "SELECT id FROM approval_requests WHERE tenant=%s", (tenant,)
                ).fetchall()
            ]
            for request_id in ids:
                for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
                    conn.execute(
                        f"DELETE FROM {table} WHERE thread_id=%s",
                        ("approval:" + request_id,),
                    )
            conn.execute("DELETE FROM background_jobs WHERE tenant=%s", (tenant,))
            conn.execute("DELETE FROM execution_runs WHERE request_id = ANY(%s)", (ids,))
            conn.execute("DELETE FROM approval_requests WHERE tenant=%s", (tenant,))
            conn.execute("DELETE FROM audit_events WHERE tenant=%s", (tenant,))
        conn.commit()


@pytest_asyncio.fixture
async def audit_env(approval_connections):
    url = os.getenv("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL required")
    tenant = "audit-test-" + uuid4().hex
    other = "audit-test-" + uuid4().hex
    service = ApprovalService(url, ApprovalPolicy(), pool=approval_connections)
    owner = PolicySubject(id="requester", role="admin", tenant=tenant)
    reviewer = PolicySubject(id="reviewer", role="admin", tenant=tenant)
    admin = PolicySubject(id="auditor", role="admin", tenant=tenant)
    try:
        yield service, owner, reviewer, admin, tenant, other
    finally:
        cleanup(url, tenant, other)


def count(url, tenant, action=None):
    with psycopg.connect(url) as conn:
        if action:
            return conn.execute(
                "SELECT count(*) FROM audit_events WHERE tenant=%s AND action=%s",
                (tenant, action),
            ).fetchone()[0]
        return conn.execute(
            "SELECT count(*) FROM audit_events WHERE tenant=%s", (tenant,)
        ).fetchone()[0]


async def snapshot():
    return (await invoke())[0]


async def submit(service, owner):
    return await service.create(
        PlanningRequest(text=TEXT, today=TODAY), owner, str(uuid4()), snapshot
    )


@pytestmark_db
async def test_concurrent_appends_are_serialized_into_one_chain(audit_env):
    """8 个并发追加：链头串行、无分叉、无丢失，verify 通过。"""
    service, _, _, admin, tenant, _ = audit_env
    pool = service.pool

    async def append(i):
        async with pool.connection() as conn:
            return await service.audit.append(
                conn, tenant, f"user:u{i}", "approval.submit", {"i": i}, f"req-{i}"
            )

    hashes = await asyncio.gather(*(append(i) for i in range(8)))
    with psycopg.connect(service.url) as conn:
        rows = conn.execute(
            "SELECT entry_hash, prev_hash, payload FROM audit_events WHERE tenant=%s ORDER BY id",
            (tenant,),
        ).fetchall()
    assert len(rows) == 8
    # asyncio.gather 按传入顺序返回，表的 id 顺序才是链顺序：两者不能直接比较。
    # 断言的是集合完整 + 单链无分叉，这才是并发追加要保证的性质。
    assert {r[0] for r in rows} == set(hashes)
    assert rows[0][1] is None
    for previous, current in pairwise(rows):
        assert current[1] == previous[0]
    assert len({r[0] for r in rows}) == 8
    assert len({r[1] for r in rows if r[1]}) == 7  # 没有两条记录共用同一个前驱
    # 每个载荷恰好出现一次，没有丢失也没有重复追加
    assert sorted(r[2]["i"] for r in rows) == list(range(8))
    assert (await service.audit.verify(admin))["valid"] is True


@pytestmark_db
async def test_identical_content_in_two_tenants_does_not_collide(audit_env):
    """回归：v1 正文不含租户，两个租户的首条相同内容会撞全局唯一索引。"""
    service, _, _, _, tenant, other = audit_env
    async with service.connection() as conn:
        first = await service.audit.append(conn, tenant, "user:u1", "approval.submit", {"i": 1})
        second = await service.audit.append(conn, other, "user:u1", "approval.submit", {"i": 1})
    assert first != second
    assert count(service.url, tenant) == 1
    assert count(service.url, other) == 1


@pytestmark_db
async def test_legacy_v1_rows_still_verify(audit_env):
    """历史行按 v1 正文校验；新旧混排时整条链仍然有效。"""
    service, _, _, admin, tenant, _ = audit_env
    legacy_payload = {"i": 0}
    legacy_hash = entry_hash(None, legacy_body("user:old", "approval.submit", legacy_payload))
    with psycopg.connect(service.url) as conn:
        conn.execute(
            "INSERT INTO audit_events(tenant,request_id,actor,action,payload,prev_hash,entry_hash) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (
                tenant,
                "legacy-1",
                "user:old",
                "approval.submit",
                Jsonb(legacy_payload),
                None,
                legacy_hash,
            ),
        )
        conn.commit()
    async with service.connection() as conn:
        await service.audit.append(conn, tenant, "user:new", "approval.decide", {"i": 1})
    result = await service.audit.verify(admin)
    assert result["valid"] is True and result["checked"] == 2


@pytestmark_db
async def test_tampered_payload_and_deleted_row_are_detected(audit_env):
    service, _, _, admin, tenant, _ = audit_env
    async with service.connection() as conn:
        for i in range(3):
            await service.audit.append(conn, tenant, "user:u1", "approval.submit", {"i": i})
    with psycopg.connect(service.url) as conn:
        conn.execute(
            "UPDATE audit_events SET payload=%s WHERE tenant=%s AND (payload->>'i')='1'",
            (Jsonb({"i": 99}), tenant),
        )
        conn.commit()
    tampered = await service.audit.verify(admin)
    assert tampered["valid"] is False and tampered["reason"] == "entry_hash_mismatch"

    # 按 id 删除中间那一行（此时 payload 已被改写，不能再按 payload 定位）
    with psycopg.connect(service.url) as conn:
        middle = conn.execute(
            "SELECT id FROM audit_events WHERE tenant=%s ORDER BY id LIMIT 1 OFFSET 1",
            (tenant,),
        ).fetchone()[0]
        conn.execute("DELETE FROM audit_events WHERE id=%s", (middle,))
        conn.commit()
    broken = await service.audit.verify(admin)
    assert broken["valid"] is False and broken["reason"] == "prev_hash_discontinuity"
    assert broken["broken_at"] != middle  # 断点报在后一条：它的 prev 已找不到前驱


@pytestmark_db
async def test_submit_audit_failure_leaves_no_request_row(audit_env, monkeypatch):
    """注入：审计写失败时，申请行必须不存在——不能留下"没人能解释"的申请。"""
    service, owner, _, _, tenant, _ = audit_env

    async def boom(*args, **kwargs):
        raise psycopg.OperationalError("simulated_audit_outage")

    monkeypatch.setattr(AuditChain, "append", boom)
    with pytest.raises(ApprovalError, match="approval_storage_unavailable"):
        await submit(service, owner)
    assert count(service.url, tenant) == 0
    with psycopg.connect(service.url) as conn:
        remaining = conn.execute(
            "SELECT count(*) FROM approval_requests WHERE tenant=%s", (tenant,)
        ).fetchone()[0]
    assert remaining == 0


@pytestmark_db
async def test_decide_audit_failure_leaves_decision_unset(audit_env, monkeypatch):
    """注入：审批审计写失败时，决定不得生效，也不得留下部分状态。"""
    service, owner, reviewer, _, tenant, _ = audit_env
    row = await submit(service, owner)
    assert count(service.url, tenant, "approval.submit") == 1

    async def boom(*args, **kwargs):
        raise psycopg.OperationalError("simulated_audit_outage")

    decision = ApprovalDecision(
        decision="approve",
        reason="审核完成",
        plan_hash=row["plan_hash"],
        operation_id=str(uuid4()),
    )
    monkeypatch.setattr(AuditChain, "append", boom)
    with pytest.raises(ApprovalError, match="approval_storage_unavailable"):
        await service.decide(row["id"], decision, reviewer)

    with psycopg.connect(service.url) as conn:
        stored = conn.execute(
            "SELECT decision FROM approval_requests WHERE id=%s", (row["id"],)
        ).fetchone()[0]
    assert stored is None, "审计失败后决定不得落库"
    assert count(service.url, tenant, "approval.decide") == 0

    # 恢复审计后同一决定可以正常生效，且只写一条审计
    monkeypatch.undo()
    done = await service.decide(row["id"], decision, reviewer)
    assert done["status"] == "approved_ready"
    assert count(service.url, tenant, "approval.decide") == 1


@pytestmark_db
async def test_creation_key_replay_does_not_duplicate_audit(audit_env):
    """重放同一创建键：一次申请、一条提交审计。"""
    service, owner, _, _, tenant, _ = audit_env
    key = str(uuid4())
    request = PlanningRequest(text=TEXT, today=TODAY)
    first = await service.create(request, owner, key, snapshot)
    second = await service.create(request, owner, key, snapshot)
    assert first["id"] == second["id"]
    assert count(service.url, tenant, "approval.submit") == 1
    with psycopg.connect(service.url) as conn:
        requests = conn.execute(
            "SELECT count(*) FROM approval_requests WHERE tenant=%s", (tenant,)
        ).fetchone()[0]
    assert requests == 1


@pytestmark_db
async def test_chain_read_requires_visibility_of_the_request(audit_env):
    """按申请读链沿用同一套可读性判断：别的租户看不见这条链。"""
    service, owner, _, _, _tenant, _other = audit_env
    row = await submit(service, owner)
    outsider = PolicySubject(id="outsider", role="admin", tenant="elsewhere")
    with pytest.raises(ApprovalError, match="approval_not_found"):
        await service.audit.chain(outsider, row["id"])
    items = await service.audit.chain(owner, row["id"])
    assert items[0]["action"] == "approval.submit"
    # created_at 是带时区的 timestamptz；比较时刻而不是字符串（宿主库按会话时区回显）
    assert datetime.fromisoformat(items[0]["created_at"]) <= datetime.now(UTC)
