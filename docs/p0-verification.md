# P0 验证报告：审计一致性与可运行基线

> 本文保留 2026-10-26 的阶段记录，不能用作当前工作区通过证明。2026-10-27 的 P0/P1 剩余修复、真实 PostgreSQL + Rego + API 联动结果见 [本轮复验报告](p0-p1-closure-verification.md)。

日期：2026-10-26。阶段：P0（只修基线与必要测试，不含新业务）。
代码基线：`main` 分支工作区，含本次未提交改动（`git status` 见文末）。
ADR：[0019](design-decisions/0019-audit-atomicity-and-binding.md)。

## 1. 解决的用户问题

提交、审批、开工三个动作此前**全部不可用**：`AuditChain.append` 把 Python `dict`
直接绑定到 psycopg 的 `payload JSONB` 参数，抛出 `cannot adapt type 'dict'`，
被上层包装成 `approval_storage_unavailable`。入职申请无法提交，审批无法落库，
后台无法开工。修复后整条链路重新可用，并且三处关键转移做到"业务写入与审计
同生共死"。

## 2. 修复前实测基线（本次亲自复现，不引用历史数字）

在独立数据库 `caseflow_dev_p0`（PostgreSQL 16.15，pgvector）上：

```text
uv run pytest tests/test_approval_integration.py \
               tests/test_execution_integration.py \
               tests/test_saga_integration.py -q
→ 12 failed, 1 passed, 28 errors
```

根因统计：11 处 `psycopg.ProgrammingError: cannot adapt type 'dict' using
placeholder '%s'`，11 处由它引发的 `approval_storage_unavailable`，
1 处子进程 `worker failed to persist interrupt`（同一根因的连带结果）。

直接复现脚本（不经过 pytest）：

```python
await svc.audit.append(
    conn, "repro-tenant", "user:u1", "approval.submit", {"plan_hash": "x"}, request_id="req-1"
)
# psycopg.ProgrammingError: cannot adapt type 'dict' using placeholder '%s' (format: AUTO)
#   at core/audit/chain.py:49
```

## 3. 修改内容

### 3.1 `core/audit/chain.py`

- `payload` 用 `psycopg.types.json.Jsonb` 包装后绑定。
- 每次追加在自己的事务里完成：`pg_advisory_xact_lock(hashtext('audit:<tenant>'))`
  → 取链头 → 插行 → 提交。事务级锁随提交/回滚自动释放，不再依赖手动解锁。
- **`id` 在拿到锁之后显式取号**（`nextval(pg_get_serial_sequence(...))`）。
  默认 autoincrement 会在 INSERT 时发号，并发事务可能先拿号后提交，
  导致"按 id 升序"与"按链顺序"不一致，`verify()` 误报 `prev_hash_discontinuity`。
  这是本次并发测试真实抓到的缺陷，不是理论风险。
- 哈希正文升级为 v2：`{v, tenant, request_id, action, actor, payload}`。
  旧正文只有 `{action, actor, payload}`，两个租户的首条相同内容会算出同一摘要，
  撞上 `uq_audit_events_entry_hash` 全局唯一索引，**第二个租户的首次写入直接失败**。
- `verify()` 先按 v2 校验，不匹配再按 v1 校验，历史行继续有效。
- 明确写进 docstring 与 ADR：这是防篡改**检测**，不是防篡改**存储**，
  持有数据库写权限的人可以整体重算整条链。

### 3.2 `core/graph/approval_service.py`

- `create()`：`INSERT approval_requests` 与 `approval.submit` 审计放进同一个
  `conn.transaction()`。`drive()`（图 checkpoint 推进）仍在事务外——它可重入，
  崩溃后由 `recover()` 依据已提交的 snapshot 修复。
- `decide()`：`UPDATE ... SET decision` 与 `approval.decide` 审计同事务。

### 3.3 `core/jobs/service.py`

- `execute()`：`INSERT background_jobs ... ON CONFLICT` 与 `execution.start`
  审计同事务。worker 不可能领取到一个"开工没有进审计链"的任务。

### 3.4 `apps/api/evals.py`

- 评测看板 `_cache` 改为按运行自身的 `finished_at`/`started_at` 倒序，
  文件 mtime 只作兜底。原实现只按 `st_mtime` 排序，在 tmpfs / 容器层 /
  部分 Windows 文件系统上同一批文件的 mtime 完全相同，排序退化成目录顺序，
  "最新运行排第一"的语义丢失。

### 3.5 测试

- `tests/test_audit_chain.py`：**删除全部假连接测试**，改为 11 项（3 纯函数 +
  8 真实 PostgreSQL）。覆盖并发追加单链、跨租户同内容不撞键、历史 v1 行校验、
  篡改/删除检测、提交/审批两处审计失败注入、创建键重放不重复写、
  按申请读链的可见性。
- `tests/test_background_integration.py`：新增"开工审计失败不得留下可领取任务"。
- `tests/test_planning.py`、`tests/test_evaluation.py`：检索注入测试替身补
  `Ranked(hits=...)`，恢复断言到 `retrieved_instruction_injection` 原语义
  （此前失败原因是 `AttributeError: no attribute 'superseded'`）。
- `tests/test_policies_api.py`、`tests/test_evals_api.py`：夹具改为在
  lifespan 启动**之后**注入 `FakePolicy`，退出前还原。原写法被 lifespan 覆盖成
  连真 OPA 的客户端，测试因 OPA 不可达而全 403。

### 3.6 迁移与策略

无新迁移。`0011_audit_events` 的列与索引不变（只调整了一处注释换行）。
`policies/authz.rego` 本阶段未改——P0 不涉及授权模型。

## 4. 实际运行的验证

环境：Ubuntu 24 容器，PostgreSQL 16.15 + pgvector（宿主机 `172.16.10.254:5432`），
Redis 16（`172.16.10.254:6379/9`，独立 db 号，不碰演示数据），独立数据库
`caseflow_dev_p0`（`alembic upgrade head` 到 `0011`）。**未对演示库 `caseflow`
执行任何写操作或 `downgrade`。**

| 命令 | 结果 |
|---|---|
| `pytest tests/test_audit_chain.py` | 11 passed |
| `pytest tests/test_approval_integration.py tests/test_execution_integration.py tests/test_saga_integration.py` | 41 passed（修复前 12F/1P/28E） |
| `pytest tests/test_background_integration.py` | 20 passed |
| `pytest -m "not integration"` | 495 passed |
| `pytest -m integration` | 118 passed |
| `pytest`（全量） | **614 passed / 0 failed / 0 skipped**，172s |
| `ruff check .` | All checks passed |
| `ruff format --check`（本次改动文件） | 3 files already formatted |
| `vitest run`（8 个文件，分批） | **50 passed** |
| `vue-tsc --noEmit` | 通过 |
| `vite build --outDir /tmp/cfbuild` | 通过（`dist/` 在挂载盘上不可删除，故输出到临时目录） |

### 使用到的替身（必须明示）

- **OPA**：审批测试沿用 `ApprovalPolicy` 假策略（测试文件原有写法）。
  Rego 规则本身未在本阶段验证，P1 才需要真 OPA。
- **供应方**：`SupplierGateway` 直连真实 `MockCorp`（`apps/mockcorp/service.py`
  + `PostgresStore`），事务与幂等逻辑是真的；HTTP 层未起独立进程。
- **模型**：`ApprovalPolicy`/`invoke()` 走规则路径，未调用任何真实模型 API。
- **Redis**：真实实例，但用独立 db 号。
- 未使用：任何真实付费 SaaS、真实 GitHub/Jira。

## 5. 可重复的成功场景

1. **入职全链路**：多轮追问 → 补齐 → 预演 → 提交 → 另一身份审批 →
   12 步 MockCorp 执行 → 幂等重放（`test_conversation_clarify_preview_approve_execute_and_replay`）。
   断言：3 个用户建成、12 次供应方调用、重放不产生新调用、快照不含姓名。
2. **审计链可校验**：8 个并发追加 → 8 行、单链、无分叉、payload 无丢失，
   `verify()` 返回 `valid: true`；篡改 payload 报 `entry_hash_mismatch`；
   删除中间行报 `prev_hash_discontinuity`。
3. **跨租户同内容**：两个租户写入相同 actor/action/payload，各得独立摘要，
   各 1 行，互不碰撞。
4. **崩溃恢复**：审批提交后强杀进程，重启后 `recover()` 修复，无重复审批；
   决策提交后崩溃，重试返回同一决定而不改变赢家。

## 6. 关键失败场景（均已验证）

| 注入点 | 断言 | 用例 |
|---|---|---|
| 提交时审计写失败 | 申请行不存在、审计 0 条 | `test_submit_audit_failure_leaves_no_request_row` |
| 审批时审计写失败 | `decision` 为 NULL、审计 0 条；恢复后同一决定可生效且只写 1 条 | `test_decide_audit_failure_leaves_decision_unset` |
| 开工时审计写失败 | 无 `background_jobs` 行、供应方零副作用 | `test_audit_failure_leaves_no_runnable_job` |
| 创建键重放 | 1 条申请、1 条审计 | `test_creation_key_replay_does_not_duplicate_audit` |
| 跨租户读链 | `approval_not_found` | `test_chain_read_requires_visibility_of_the_request` |
| 历史 v1 行 | 新旧混排整条链仍 `valid` | `test_legacy_v1_rows_still_verify` |

## 7. 兼容性边界

- **历史审计行**：v1 正文的行继续可校验；新行一律 v2。两种正文的摘要不同，
  但 `verify()` 双模式兼容，不要求重写历史。
- **未改迁移**：`0011` 的表结构与索引保持不变；`id` 改为显式取号不需要迁移，
  因为列本身已有序列默认值。
- **并发语义**：链头串行靠事务级 advisory lock，同一租户的审计追加是串行的。
  审批生命周期是低频写入，可接受；**不适合作为高频事件流**（ADR-0019 已写明）。
- **崩溃窗口**：审计与业务同事务，但 `drive()` 在图恢复与业务提交之间仍有窗口；
  这是设计上可修复的窗口（`recovery_needed` 标记 + `recover()`），不是数据丢失。

## 8. 未完成项与下一阶段依赖

1. **P1 未开始**：`policies/authz.rego` 仍只认 `admin` 创建/审批/执行。
   普通员工与主管的申请权、部门范围、自审批禁止均未实现。这需要**真 OPA**
   （本环境可拉静态二进制，未在本阶段验证）。
2. **无组织范围校验**：`approval.read` 目前是租户级，不区分部门。
3. **评测看板排序改动**只修了"最新优先"的确定性，未改去重策略本身。
4. **两处既有未格式化文件** `apps/api/policies.py`、`apps/api/approvals.py`
   属于他人未提交改动，本次未触碰。
5. **前端 E2E**（`npm run test:browser`，Playwright）未运行，本阶段无前端改动。
6. 审计未做周期锚点签名，链长度增长后的验证成本是线性扫描。

## 9. 环境说明（供复现）

宿主机服务地址为 `172.16.10.254`（沙箱内的 `127.0.0.1` 指向容器自身，宿主机
网关 `172.16.10.1` 不转发 TCP）。沙箱每次 bash 调用是独立 PID namespace，
所以数据库进程与测试必须在同一次调用内完成。`http_proxy` 会让 `urllib` 类请求
走代理并得到 502，探活时应使用裸 socket 或 `psycopg`。

```bash
export DATABASE_URL="postgresql://caseflow:***@172.16.10.254:5432/caseflow_dev_p0"
export REDIS_URL="redis://172.16.10.254:6379/9"
uv run pytest -q
```

验证完成后应删除 `caseflow_dev_p0`（本次保留以便复核，不属于演示数据）。
