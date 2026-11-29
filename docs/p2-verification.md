# P2 双关口自动办理验收

日期：2026-10-28。范围：当前未提交工作区上的 P2 增量及 P3 共用授权契约。保留原有 P0/P1、只读预演和 CI 隔离机制；本报告不把历史验证数字算作本轮证据。

本报告保留 P2 交付时点的结论；后续 P3-A/P3-B 及本次 P2 回归的最新统一验收见 [P3-B 验证报告](p3b-verification.md)。

## 验收结论

**P2 最小业务闭环通过本地验收；P3-A 可以开始，P3-B 尚未完成。** 最终后端全量 **741 passed**，其中新增阶段联动 **36 项**；前端 **58 passed**，OPA **37/37 passed**，类型、构建、静态检查通过。限定业务是**非付费入职基础资源 → 独立安全审批 → 访问权限**，不是完整入职产品、离职接管或采购系统。

## 解决的问题与实际流程

以前整单审批后停在 `approved_ready`，需要浏览器另行调用 execute。本轮新增显式选择的 v2 流程：

1. 员工生成并查看预演，明确确认受限自动办理。服务器凭证绑定本人的原始申请和真实执行计划，不能换人或换参数复用脱敏计划。
2. 提交后，LangGraph 在 `gate_foundation` 持久挂起。真实组织中的部门主管、且具备相应角色和范围者，确认用人需求后批准。
3. 原 PostgreSQL 后台任务机制自动执行账号与邮箱创建，真实持久 MockCorp 产生两个资源和两个正式收据；仓库成员和工单调用数为零。
4. 同一流程在 `gate_access` 再次持久挂起。另一位范围内的安全审批人确认仓库访问；第一关签字人、本人、越范围人员均不能代签。
5. worker 自动完成仓库成员与入职工单，核对共四个实际资源和四个正式收据。整个新流程不调用 execute，浏览器不在线也能推进。

缺少实际主管或独立安全审批人时显示 `pending_assignment`，没有 admin 候补。第二关拒绝保留已经创建的账号/邮箱，未获准的仓库与工单调用为零。页面展示关口、候选责任人、阻塞原因、真实步骤结果和持久业务事件；预演中的“待资源/财务核验”仍与“预演通过”分开。

## 实现与契约

| 文件 | 本轮增量 |
|---|---|
| `migrations/versions/0013_stage_gates.py` | 申请版本、自动意图、当前关口；`approval_gates`、`workflow_events`；状态和游标索引 |
| `core/graph/approval.py`、`approval_service.py`、`stages.py` | 两个持久审批 interrupt 与阶段结果 interrupt；可信路由、独立签字、决定幂等、checkpoint 修复、取消和终态保护 |
| `core/graph/onboarding.py`、`contracts.py` | 显式自动确认字段；P3 资源版本/报价版本的严格输入契约，未扩展业务动作 |
| `core/jobs/service.py`、`core/tools/execution.py` | 复用原任务、执行日志与稳定业务幂等键；仅运行本阶段步骤；未知结果先查原收据，不运行整单 Saga |
| `core/tools/payload.py`、`grant.py`、`gateway.py`、`provider_auth.py`、`stage_provider.py` | 扩展现有受限服务授权，绑定本关/阶段/步骤/参数；供应方独立重验批准事实、身份、依赖与范围 |
| `core/policy/opa_client.py`、`policies/authz.rego`、`authz_test.rego` | 可信关口能力/范围输入及真实 OPA 拒绝规则；不放宽员工或 admin 的执行权限 |
| `apps/api/main.py`、`approvals.py`、`apps/mockcorp/main.py` | 服务端确认凭证、决定 gate_id、游标事件、取消、独立受限收据读取 |
| `apps/web/src/App.vue`、`ConversationPanel.vue`、`RequestDetail.vue`、`StageTimeline.vue`、`workflow.ts` | 显式确认、关口卡、业务时间线、等待解释、取消及撤权后的显示清除 |
| `tests/test_stage_workflow_integration.py`、`tests/stage_process.py`、`apps/web/tests/stages.test.ts`、`apps/web/scripts/check-stages.mjs`、`scripts/p2_demo.py` | 数据库/策略/API/持久供应方/Redis 联动，真实进程故障注入，组件和浏览器检查，可重复演示 |

上述是本轮 P2 涉及的文件，不把工作区内既有的其他未提交文件归为本轮改动。没有修改已应用的 0011/0012 迁移，也没有重构 CI。

详细状态机和 P3 签名域见 [阶段契约](p2-stage-contract.md)，决策见 [ADR-0023](design-decisions/0023-stage-gates-and-auto-continuation.md)。API 增量：

- 原预演返回 `confirmation_digest/auto_confirmation`；凭证 15 分钟有效，绑定当前主体、租户、原始输入、真实计划和脱敏摘要。
- 原提交新增显式 `auto_execute/confirmed_plan_digest/auto_confirmation`；默认使用 v1。
- 原决定接口 v2 必须传 `gate_id`。同关口同 operation_id/主体/计划/决定/原因重试不追加签字；冲突返回 409，重试仍检查当前权限。
- `GET /v1/approval-requests/{id}/events?after=0&limit=100` 返回稳定游标、分页、关口/步骤/操作者/状态/时间/脱敏摘要；每次重新验证当前范围和人员状态。
- `POST /v1/approval-requests/{id}/cancel` 保存停止意图与审计，并保留扫描以核对在途结果。
- `POST /v1/execution-receipts` 仅供受限服务读取本申请未知步骤的原幂等收据，不开放全租户资源、余额或任意收据查询。

## 事务、授权与恢复语义

提交申请、冻结关口、自动意图、初始任务、审计和提交事件同事务。决定、首次签封的本阶段 grant、任务调度意图、决定审计和业务事件同事务。执行日志和相应步骤事件同事务。事件唯一键去重，请求内游标分配与提交串行，避免较小游标迟提交造成漏读。

业务库与 LangGraph checkpoint 明确分离：worker 用业务库已提交事实修复 checkpoint，只有图停在本阶段结果节点且对应批准有效才运行工具。阶段完成先保存业务事实与可扫描任务，再推进下一 checkpoint；崩溃不依赖 Redis 留存消息。等待关口的任务以期限为 due_at，不忙等占用 worker。

原 `ConstrainedExecutionGrant` 新增 v2 purpose、plan_version、gate_id、stage_id、contract_digest 和资源/报价版本绑定。本轮只含本阶段步骤，不包含未来关口或自动补偿白名单。首次授权的密文、issued_at/expires_at 在重启后保持相同；cf7 业务幂等键不随重签调用凭证或重启变化。网关及供应方分别重验，供应方不只相信签名或调用方的“已审批”标记。

撤销、停用、过期、计划/参数变化或 OPA 拒绝阻止下一步写入。已经经过供应方检查的在途调用可能完成，随后以真实收据确认效果并阻断后续动作；取消不能把这些事实改成“未执行”。独立收据读取允许在写授权失效后确认历史效果，不给原授权续期。必要证据不可用时退避或阻塞，不盲目写入或补偿。

另外实际复现并修复了候选查询期间取消的竞争：等待状态和任务停放现在在短事务内锁定申请并重新检查终态，不会将 `cancelled` 覆盖成 `awaiting_approval`。初次等待和两阶段之间分别有回归测试。收据核对持续不可用且后台重试耗尽时，申请、执行日志和业务事件也在同事务转为 blocked，保留未知效果，避免任务已停而页面仍显示“办理中”。

## 本次执行记录

以下均为本轮实际运行结果；后端日志位于本地忽略目录 `tmp/`，前端日志位于 `apps/web/tmp/`，没有存储访问码或数据库密码。

| 命令 | 本轮结果与证据 |
|---|---|
| `uv run python -m scripts.verify_integration -q --tb=short` | **741 passed，495.33 秒**，退出 0，无 skip；含原 P0/P1、预演与 36 项 P2 联动，验证库已删除；`tmp/p2-backend-accepted.log` |
| `uv run python -m scripts.p2_demo --faults` | **6 passed，54.66 秒**，退出 0，验证库已删除；`tmp/p2-demo-accepted.log` |
| `uv run python -m scripts.verify_integration tests/test_stage_workflow_integration.py::test_cancel_while_waiting_for_candidates_cannot_reopen_request tests/test_stage_workflow_integration.py::test_real_arq_rebuilds_lost_wakeup_and_advances_both_stages -q --tb=short` | **3 passed，21.78 秒**，退出 0，验证库已删除；`tmp/p2-cancel-race-fixed.log` |
| `uv run python -m scripts.verify_integration tests/test_stage_workflow_integration.py::test_exhausted_receipt_checks_persist_blocked_business_state -q --tb=short` | **1 passed，13.91 秒**，退出 0，验证库已删除；`tmp/p2-receipt-exhaustion-fixed.log`，后续全量继续覆盖相同锁顺序修正 |
| `npm test -- --reporter=dot`（`apps/web`） | **58 passed，10 个测试文件** |
| `npm run build`（`apps/web`） | vue-tsc 类型检查和 Vite 生产构建通过 |
| `node scripts/check-stages.mjs`（`apps/web`） | Edge 桌面/手机页面流程通过，API 使用模拟响应 |
| `node scripts/check-workspace.mjs`（`apps/web`） | 原工作台浏览器回归通过，API 使用模拟响应 |
| `opa test policies tests/policies`（本机 OPA 1.4.2） | **37/37 passed** |
| `opa fmt --diff --fail policies tests/policies` | 通过 |
| `uv run ruff check .`、`uv run ruff format --check .` | 通过，**238 个文件**格式符合要求 |
| `git -c core.whitespace=cr-at-eol diff --check` | 通过 |

前端本轮最终输出见 `apps/web/tmp/p2-frontend-release.log`、`p2-build-release.log`、`p2-stages-browser-release.log`、`p2-workspace-browser-release.log`。全量测试包含组件与数据库集成等不同层次，不能把 741 项都表述为独立 TCP 端到端测试。

中途失败也保留：一次全量暴露旧后台身份守卫错误优先级变化，已恢复原守卫顺序，未改旧断言；一次定向测试设置了不存在的 PolicyClient 属性，已改为实际 HTTP 客户端地址以产生真实 OPA 故障。此前全量 734、737、740 项通过是中间版本结果。候选查询取消测试修复前 **2 failed**，日志 `tmp/p2-cancel-race-repro.log`；收据核对耗尽测试修复前 **1 failed**，日志 `tmp/p2-receipt-exhaustion-repro.log`。修复后保留原断言，没有 skip、放宽断言或提升所有测试身份为 admin。

## 成功与关键失败场景

阶段联动覆盖以下业务断言，而不只检查返回码：

- 完整双关口、两个真实持久审批 interrupt、最终图完成；第一阶段后两类基础资源存在，第二阶段资源/写调用为零；完成后四个资源及四个 cf7 收据。
- 第二关提前调用拒绝；第二关拒绝后保留第一阶段效果，不执行未获准工具；重复决定不重复审计，冲突 payload 和并发相反决定只有一个赢家；重复 worker 投递不重复资源。
- 自审批、跨关口同人签字、缺少实际主管、缺安全角色、不合格候选不降级到 admin；越部门/租户事件读取被拒，游标分页稳定，目录停用后不能重读。
- 服务端自动确认凭证缺失、过期、换主体或更改原始人员参数被拒；付费计划不能进入最小模式。
- 审批后撤权、过期、计划快照或执行参数改变阻止自动写入；供应方拒绝签名正确但换步骤、参数、计划、租户、期限或旧授权版本的调用。
- 实际 OPA HTTP 不可达时拒绝审批和执行；原授权集成继续覆盖 OPA 未定义/错误响应、预演只读与财务信息边界。
- 提交/决定审计失败时没有孤立自动任务、关口或业务事件；原 P0 链式审计、故障注入、并发及历史兼容测试保留。
- 工具提交后丢失响应，先读取原收据再确认，不增加第二次正向调用；写授权随后过期仍可确认旧效果，后续写入停止；收据一直不可用时在重试耗尽后持久记录阻塞，实际账号仅创建一次。
- 取消或撤权与在途调用竞争，保留真实成功的第一步并阻断下一步；候选查询期间的取消不再被等待状态覆盖。
- 真实 Redis 丢失本测试队列的唤醒，`dispatch_due` 从 PostgreSQL 重建；真实 arq Worker 推进两个阶段，无 execute、无个人 Bearer 入队、最终四个收据。没有 flush 共享 Redis。

### 真实进程故障注入

`tests/stage_process.py` 启动独立 Python 子进程，达到持久故障标记后由父进程 `kill()`，确认非零退出；再启动另一个独立进程扫描 PostgreSQL 恢复。每例核对 foundation 原 grant 密文、签发时间和期限完全不变：

| 窗口 | 注入位置与恢复断言 |
|---|---|
| 挂起 | checkpoint 已停在第一关，进程终止；批准后新进程扫描执行第一阶段 |
| 决定提交后、worker 唤醒前 | 实际决定 API 返回且事务已提交，进程阻塞后强杀；不发送唤醒，新进程扫描接续 |
| 工具提交后、响应前 | MockCorp 已持久提交创建账号，在 HTTP 响应交付前阻塞后强杀；重启先查原收据，只产生一个账号 |
| 阶段提交后、下一 checkpoint 前 | 第一阶段结果和 current_gate=access 已提交，推进新 checkpoint 前强杀；重启恢复第二关挂起，未偷跑访问工具 |

本轮最终演示强杀的 PID 依次为 184628、52060、133856、222044，四例均在独立新进程扫描后恢复成功，见 `tmp/p2-demo-accepted.log`。这些是独立进程退出/重启证据，不只是重建 Python 对象。

## 真实部分、替身与未验证边界

- **真实**：本机 PostgreSQL，0013 迁移及空验证库 head → base → head，PostgreSQL checkpointer，真实 OPA 1.4.2 HTTP 进程，实际 FastAPI 路由、原域服务/执行器/网关、MockCorp PostgreSQL 资源和正式收据，Redis/arq 调度及真实 Python 进程强杀/重启。
- **HTTP/ASGI**：API 和供应方在 httpx ASGITransport 内调用；故障子进程也运行实际路由和持久供应方。未把它描述为独立 TCP 部署或完整长驻 arq 命令进程故障演练。
- **合成环境**：身份、目录、部门资源及业务数据为独立验证库合成数据；种子资源通过现有组织/供应方域服务建立。规划用现有规则模式和本地制度，不调用付费模型或真实 SaaS。故障注入会有意修改失效状态/密文或拦截响应，以验证失败边界，不直接写库制造成功业务效果。
- **浏览器**：真实 Edge 页面交互及截图，API 响应模拟，不能代替上面的真实授权或业务执行证据。截图在 `apps/web/tmp/stages/`；组件测试核对待核验展示、事件游标、撤权清除和显式确认。
- **未运行**：远端 GitHub Actions、独立 TCP 全链路、真实 MCP、外部身份系统/SaaS、真实报价或资源条件版本操作、完整 W11 多轮评测、部署与生产回滚。未修改并重跑所有 W6–W11 演示脚本；全量测试不等同于这些脚本全部运行。

## 数据库隔离与兼容

所有本轮数据库命令经 `scripts.verify_integration` 创建随机 `caseflow_verify_*` 库，迁移仅在该库执行，finally 删除本次创建的库。最终独立读取 pg_database 与 alembic_version，并和验证前 `tmp/p2-database-inventory.json` 比较：**完全一致**，既有验证库 10 个、验证后仍为相同 10 个，新增遗留 0、误删 0；基础演示库 `caseflow` 仍为 `0011_audit_events`。比对结果保存于 `tmp/p2-database-cleanup.json`。已有其他验证库不属于本轮，不清理。

0013 对旧申请默认 workflow_version=1，仍是整单批准 → approved_ready → 显式 execute；历史已批准申请不会因升级自动开工。原 snapshot、plan_hash、输入哈希、审批决定、历史 checkpoint、审计链和正式收据不重写。旧可选字段默认不进入序列化；旧整单授权无法执行 v2 申请。

有 v2 数据时降级 0013 会明确拒绝，需另做有意归档与恢复设计，不能偷偷丢弃新数据或转换成旧流程。本轮只在空隔离库做迁移往返，未对演示库 downgrade。

## 重复演示与运行条件

本地安装依赖、PostgreSQL/Redis 可达、真实 OPA 1.4.2 可发现，并且数据库账号有建库和删除自有验证库权限：

```sh
uv run python -m scripts.p2_demo
uv run python -m scripts.p2_demo --faults
uv run python -m scripts.verify_integration tests/test_stage_workflow_integration.py -q --tb=short
```

这些命令不迁移或清空演示库。页面使用现有 API/worker 时，需由维护者在自己的目标库按正常发布流程应用新增 0013、加载新 OPA、重启新版本 API/worker，并配置相应目录、主管和独立安全身份。本轮没有替用户升级已有演示库。

## P3 准入与本轮未完成项

P2 在上述限定业务与本地验收边界内通过。可以进入 P3-A，不表示完整 P3 或生产部署已验收。

P3-A 可以复用本轮契约，开始人员与外部账号显式映射、服务/紧急账号保护、Owner/工单/许可/订阅事实模型，以及带范围、版本、分页完整性和未知状态的四系统只读盘点。

P3-B 仍缺真实 MCP 客户端/服务端、可信盘点和报价版本来源、供应方 expected_version 条件提交、P3 新工具及领域并发不变量、受控恢复原语和相应真实协议验收。P2 的 resource_bindings/quote_bindings 为空只表示未核验，不能当作完整盘点或任意版本批准。

本轮不提供原地变更计划、阶段重新审批/续期、失败人工结案操作、离职员工停用后的接管、整单自动撤销或 P4 回收编排。这些请求保留已发生效果并阻塞；后续修复必须用明确的新批准/业务流程，不得重签扩大原 grant。
