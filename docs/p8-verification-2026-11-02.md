# P8 工作台与流程可视化 · 本地验收记录

日期：2026-11-02；范围：`D:\AI item\caseflow` 当前工作区。P8 只做工作台与四类业务入口的统一，
不修改 P5/P6/P7 的业务状态机，不为“退回”新增数据库状态。

## 解决的用户问题

1. 员工此前只能从“入职”入口办事，离职/采购/调权分散在不同页面；现在首页按服务端能力给出四个业务入口，
   切换业务会清空旧输入与旧预览，避免把入职事实带进另一个业务的规划器。
2. 侧栏此前对所有人显示同一组入口，或在组件里按 `role` 字符串推断 HR/财务/安全职责；
   现在由 `GET /v1/workspace/capabilities` 的 OPA 判定结果决定，隐藏入口不等于授权。
3. 申请详情此前只有阶段条与事件时间线；现在同页展示当前关口、等待原因、下一责任人、
   按依赖分层的步骤图和步骤结果，审批卡集中列出本次批准内容、金额、目标、版本与制度依据。
4. 办理中的申请此前时间线只加载一次，批准后的新事件要手动刷新；现在 4 秒游标增量续读，
   id 去重、游标只前进，撤权或出错时清空已显示事件并退避重试。

## 修改文件

后端：

- `apps/api/workspace.py`（新增）：只读能力视图，逐项 OPA 判定，探针上下文与真实路由一致，
  无目录记录/无凭据时 fail-closed。
- `apps/api/main.py`：注册 `workspace_router`。
- `tests/test_p8_workspace_policy.py`（新增）：真实 OPA 求值的角色能力差异、部门范围、资金能力、失败关闭。
- `tests/test_p8_workspace_integration.py`（新增）：真实 OPA + 隔离 PostgreSQL，经 ASGI HTTP 调用能力接口。
- `docs/design-decisions/0039-workspace-capabilities-and-business-entries.md`（新增）及索引。

前端：

- `apps/web/src/session.ts`：新增服务端能力状态。
- `apps/web/src/App.vue`：登录后读取能力；导航与首页业务入口由能力驱动；四类业务入口与切换清空；
  退出时清空能力。
- `apps/web/src/PersonnelPanel.vue`：接受 `initialMode`，供“离职/权限变更”入口直达。
- `apps/web/src/RequestDetail.vue`：流程概览（当前关口/等待原因/下一责任人）、步骤 DAG 与结果、审批卡；
  “拒绝并记录理由”文案明确其为退回补充。
- `apps/web/src/StageTimeline.vue`：游标轮询、去重、错误清空与退避。
- `apps/web/src/workflow.ts`：`BusinessType` 类型。
- `apps/web/src/workspace.css`：入口、关口轨道、审批卡与移动断点样式。
- `apps/web/tests/p8-workspace.test.ts`（新增）。

无数据库迁移，无策略文件变更，无历史申请/计划哈希/幂等键改动。

## API 契约

`GET /v1/workspace/capabilities`（新增，只读，Bearer 鉴权）：

```json
{
  "can_review_requests": true, "can_execute": false, "can_authorize_recovery": false,
  "can_reconcile": false, "can_resolve": false, "can_request_procurement": true,
  "can_read_ledger": false, "can_manage_threshold": false,
  "can_prepare_personnel": false, "can_confirm_personnel": true,
  "can_review_handover": false, "can_read_personnel": true,
  "readable_inventory_systems": ["identity", "code"],
  "tenant": "demo", "member_active": true,
  "managed_departments": ["front"], "roles": ["hr"]
}
```

## 本轮实际运行

| 命令 | 结果 |
|---|---|
| `python -m pytest tests/test_p8_workspace_policy.py -q`（真实 OPA 二进制） | 10 passed |
| `python -m scripts.verify_integration tests/test_p8_workspace_integration.py -q` | 7 passed，隔离库 `caseflow_verify_*` 迁移 head→base→head，结束后只删自有库 |
| `python -m pytest tests -m "not integration" -q`（真实 PostgreSQL 5433 + OPA 在 PATH） | 552 passed，0 failed，0 skipped，123.96s |
| `python -m scripts.verify_integration tests/test_p0_p1_http_closure.py -q` | 22 passed，28.17s |
| `apps/web`: `vitest run` 分块（roles/stages/dag/evidence、approval/assets/asset-operations/conversation、workspace/personnel、procurement/recovery、memory/traces、p8-workspace） | 全部通过：roles/stages/dag/evidence 17、approval/assets/asset-operations/conversation 31、workspace/personnel 11、procurement/recovery 11、memory/traces 7、p8-workspace 5；补跑复核 approval/assets/conversation 27、asset-operations/procurement/recovery 15、workspace/personnel/dag 16、memory/traces/evidence 11，合计 82 项（原有 77 + 新增 5） |
| `apps/web`: `npm run build`（含 `vue-tsc --noEmit`） | 通过，退出码 0 |
| `ruff check .` / `ruff format --check .` | All checks passed / 407 files already formatted |

环境说明：本沙箱无 Docker、无系统 PostgreSQL/OPA，使用 pgserver 提供的 PostgreSQL 16 与官方 OPA 1.22 静态二进制；
PostgreSQL/OPA 与测试在同一进程组内启动，避免跨调用回收。测试使用合成身份和隔离数据库，没有调用真实付费供应商。

## 可重复的成功场景

1. 员工登录 → 首页四个业务入口 → 采购入口进入软件采购页；离职入口进入人员变动页并预选“离职交接”。
2. HR 登录 → 能力接口返回 `can_confirm_personnel: true`、`can_review_requests: true` → 侧栏出现人员变动。
3. 实习生 → 无“待我审批”、无人员变动；尝试打开能力接口无凭据返回 401。
4. 财务（有高额审批能力、无 `inventory.finance`）→ `can_read_ledger: false`，账务页入口隐藏；服务端账务接口仍会独立拒绝。
5. 主管打开待审详情 → 流程概览显示关口、等待原因与下一责任人；审批卡显示 2 人目标、高风险项数与计划哈希前缀。

## 关键失败场景

1. 能力接口不可用：前端按“无职责入口”处理，不根据角色名放开财务/人事页面（组件测试覆盖）。
2. 页面无审批资格或为申请人本人：仍显示“批准计划/拒绝并记录理由”以外的说明，不出现可点击按钮。
3. 退回不填原因：按钮禁用；服务端 `ApprovalDecision` 同样要求拒绝原因（既有策略未改）。
4. 事件轮询鉴权失效：清空已显示事件、显示错误并按 15 秒退避，不保留敏感缓存。
5. 切换业务：旧预览、旧问题、旧幂等键被清空，组件按 `formKey` 重建。

## 未完成与边界

- 未实现 SSE；本期使用 4 秒游标轮询，满足断线续读、去重与顺序，但不承诺实时。
- “退回补充”在状态机中仍是 `rejected`；若需要“补正后在同一申请上继续”，需要新的状态与迁移，属于后续阶段。
- 浏览器真实页面联调（真实 Edge + API/worker/PG/OPA/MCP）本轮未重跑 P5–P7 全链路页面；
  本轮页面相关验证以组件测试、类型检查与构建为准，历史 P7 浏览器证据不能代替本轮。
- 多账户、部门预算、真实 SaaS 供应商不在 P8 范围。
