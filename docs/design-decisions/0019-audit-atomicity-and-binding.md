# ADR-0019：审计追加的事务原子性、哈希绑定与跨租户去重

- 状态：已接受（2026-10-26，P0）
- 关联：`0011_audit_events.py`、`0018-audit-chain.md`、`core/audit/chain.py`、
  `core/graph/approval_service.py`、`core/jobs/service.py`

## 问题

ADR-0018 声称"每一步都复用调用方已有的 `session(lock_id)` 事务与行锁，不新开会话"。
P0 复核发现这句话与实现不符，共有三处：

1. **写入直接失败。** `AuditChain.append` 把 `dict` 直接绑定到 `payload JSONB` 参数，
   psycopg 报 `cannot adapt type 'dict'`。上层把它转成 `approval_storage_unavailable`，
   于是提交、审批、开工三个关键转移全部不可用——12 个集成测试失败、28 个初始化错误
   都由此连带产生。
2. **没有事务。** `approval_pool` 是 `autocommit=True`。`session()` 只是借出连接，
   `pg_try_advisory_lock` 是会话级锁，二者都不开事务。业务写入与审计追加分处两条
   自动提交语句，中间崩溃即出现"有申请没有审计"或"有审批决定没有审计"。
3. **哈希没有绑定租户。** `entry_hash` 的正文只有 `{action, actor, payload}`。
   两个租户出现相同 actor/action/payload 且都是首条时，会算出同一个哈希，
   撞上 `uq_audit_events_entry_hash` 全局唯一索引——**第二个租户的首次审计写不进去**。
   同一个空 payload 的租户在测试里很容易撞上，但生产环境是真实故障。

## 决定

1. **每次追加在自己的数据库事务里完成。** `append()` 内部开 `conn.transaction()`，
   事务内顺序是：取同租户链头 → 插审计 → 提交。调用方在 `create()`/`decide()`/
   `execute()` 里把业务写入（`INSERT approval_requests`、`UPDATE ... SET decision`、
   `INSERT background_jobs`）放进同一个事务块，使得"业务行存在"与"审计行存在"
   要么同时成立，要么同时不成立。图 checkpoint 推进（`drive()`）留在事务之外：
   它可重入，且崩溃后由 `recover()` 依据已提交的 snapshot 与 decision 修复。
2. **链头串行用事务级 advisory lock，不用会话级。** 事务内先
   `pg_advisory_xact_lock(hashtext(tenant))`，提交/回滚时由 PostgreSQL 自动释放，
   不依赖归还连接前手动解锁。会话级 `pg_try_advisory_lock` 继续只服务于
   "同一申请不许并发执行"这一用途，两者语义分开。
3. **哈希正文升级为 v2，显式绑定租户与请求身份：**

   ```text
   entry_hash = sha256(prev_hash || canonical({
       "v": 2,
       "tenant": <tenant>,
       "request_id": <request_id or null>,
       "action": ...,
       "actor": ...,
       "payload": ...
   }))
   ```

   `canonical()` 的规范化规则不变（键排序、紧凑分隔、UTF-8 不转义），所以
   数据库里 JSONB 往返后的字典仍能重算出同一摘要。
4. **历史行保持可校验。** `verify()` 先按 v2 校验；不匹配时再按 v1
   （`{action, actor, payload}`，无 `v`/`tenant`/`request_id`）校验一次，
   兼容 0011 之前写入的行。两种都失败才判 `entry_hash_mismatch`。
   `0011` 迁移的列与索引不变——本次只改哈希正文，不改表结构。
5. **不声称防篡改。** 链只能发现"有人在数据库里改了 payload 或删了中间行"。
   拥有数据库写权限的管理员可以整体重算整条链。这不是防篡改存储，
   README / ADR 的表述应保持这个边界。

## 代价

- 每次追加多一次事务与一把事务级锁；审批生命周期是低频写入，可接受。
  文档明确它不适合作为高频事件流。
- v2 哈希改变了摘要值。由于 `0011` 建表与写入都是同一轮未发布改动，
  没有外部依赖旧摘要的地方；`verify()` 的双模式校验保证即便存在旧行也能通过。
- `append()` 在事务内取链头，持锁时间覆盖一次 INSERT；若将来单次追加需要
  等待远程调用，必须先把远程调用移出事务，不能在锁内等网络。

## 复核点

若审计量增长到影响审批写入延迟，或需要"每次工具调用可审"，改为异步审计通道 +
周期锚点签名；届时本 ADR 的"同步、关键转移、单事务"三个前提都不再成立。
