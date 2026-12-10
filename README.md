# CaseFlow（事务官）

CaseFlow 是一个企业事务办理助手，面向软件席位采购、入职、离职与转岗。员工通过对话发起需求，助手查验制度、目录与库存并生成可预览的草稿。员工确认提交后，工作台按角色分派审批，后台记录执行结果、供应方回执与审计事件。

[![CI](https://github.com/HZR0912/caseflow/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/HZR0912/caseflow/actions/workflows/ci.yml)

## 当前开发进度

**采购助手 V2 已完成本阶段开发**（业务代码提交 `2b893e8`）。支持多商品草稿、库存与预算查验、确认提交和分角色审批。提交后可按权限跟进交付、申请席位换绑或停用退款。可按[采购职责与真人验收流程](docs/procurement-role-handoff-acceptance.md)切换员工、主管和财务核对同一申请。

下一阶段继续开发入职、离职和转岗助手。采购界面的视觉调整另行安排。演示环境使用 MockCorp 与合成数据，启动与清理见[隔离交付说明](docs/p9-delivery-usage.md)。下方保留各阶段的历史验收记录。

### 多人采购演示登录

本机生成的 `tmp/procurement-chat-demo/company-logins.md` 列出 10 个演示账号，涵盖员工、HR、部门主管、上级主管和共享财务。用对应行的访问码登录，退出后可直接换人。

首次启动或需要一套空白业务数据时，在项目根目录运行 `.\.venv\Scripts\python.exe -m scripts.procurement_chat_demo start --company`。新实例会生成新码，通过全部身份和采购目录核对后才更新上面的名单。普通重登不用重新启动。名单仅在本机生成，不随仓库分发。

[采购职责与真人验收流程](docs/procurement-role-handoff-acceptance.md)：员工小额单、主管大额单、预算与代办权限拦截；按同一申请编号换人核对。

### 本地集成回归范围

日常定向验证：`python -m scripts.verify_integration tests/test_t12_revision_integration.py -q`。可指定多个测试文件，或用 `文件.py::测试函数` 只跑一项。
显式全仓回归：`python -m scripts.verify_integration --all-integration -m integration -q`。未选具体文件或节点时，入口在建库前退出；全量集成须显式开启。

## D10 交付入口（2026-11-10）

D10 已完成演示交付、文档补齐和独立复核。交付只使用隔离验证依赖与 MockCorp 合成数据；本轮新增真实模型调用为 0，D9 费用台账未被重置或挪用。

- [D10 验收报告](docs/d10-acceptance-report-2026-11-10.md)：本轮新验证、D9 适用证据、风险和完成判定。
- [双界面使用说明](docs/d10-dual-interface-usage-2026-11-10.md)：助手、工作台、角色职责、确认和阻塞状态。
- [演示环境与三条操作单](docs/d10-demo-runbook-2026-11-10.md)：启动、健康检查、停止、清理、截图和核验命令。
- [合成身份与职责](docs/d10-synthetic-identities-2026-11-10.md)：员工、主管、HR、财务、安全和接收人边界。
- [接口契约复核](docs/d10-contract-audit-2026-11-10.md)：D2—D9 契约与 MockCorp/真实 SaaS 边界。
- [AG01—AG18 独立复核矩阵](docs/d10-ag-matrix-2026-11-10.md)：逐项标注新验证、D9 适用、历史证据和风险。

最小演示流程使用 `scripts.p9_demo_session`。自 2026-11-12 起，`start` 按 `.env` 的办事助手模型配置启动：模型就绪时助手的查证是真实计费调用，`status` 返回的 `assistant_model` 写明当前模式；`start --no-model` 回到规则降级演示（`PLANNING_PROVIDERS=[]`）。两种模式都不会把规则结果描述成真实模型，也不会触碰真实企业账号、支付、审批、订单或第三方 SaaS。完成一次演示后必须执行停止命令，脚本只删除本次随机 `caseflow_verify_*` 数据库。

面向企业跨系统办事场景的 Agent：**听懂需求 → 查制度 → 做计划 → 预演 → 等人审批 → 执行 → 失败回滚 → 留痕可审**。

执行路径保留权限检查、人工审批、幂等重试和可追溯的部分成功结果。

完整方案见 `../CaseFlow-企业办事Agent-项目设计方案.md`。

## 历史阶段记录

前端已改为面向员工与审批主管的办事工作台：自然语言描述 → 追问补充 → 计划预览 → 确认提交，另有分步表单、我的申请、主管待办和异常处理。**制度引文可点开原文并按字符区间高亮；同主题旧版本会显式提示**。使用步骤与当前权限限制见 [工作台使用说明](docs/workspace-usage.md)，原方案实现边界见 [端到端复核](docs/end-to-end-audit.md)。

P2 新增可选的非付费入职双关口：主管确认后自动建立账号/邮箱，再由独立安全审批人确认访问权限，worker 自动完成仓库成员和工单，无需另点 execute。旧申请保留原显式开工流程。契约、运行条件和可重复演示见 [阶段授权](docs/p2-stage-contract.md)，本轮实测与 P3 准入边界见 [P2 验证报告](docs/p2-verification.md)。

P3-A 增加显式人员账号映射、Owner/许可事实和四系统受限只读盘点；工作台“资产盘点”显示持久快照、保护与未知项。模型/API/权限和 MCP 共用 schema 见 [盘点契约](docs/p3a-contract.md)，实测与 P3-B 边界见 [P3-A 验证报告](docs/p3a-verification.md)。可重复隔离演示：`uv run python -m scripts.p3a_demo`。盘点不构成回收执行授权。

P3-B 增加真实 MCP stdio 客户端/独立供应方进程、阶段受限的资产操作与条件恢复原语；新资产模式沿用 P2 两关并强制经 MCP 执行。协议、工具白名单、启动与兼容边界见 [MCP 契约](docs/p3b-mcp-contract.md)，实际验收见 [P3-B 验证报告](docs/p3b-verification.md)。可重复隔离演示：`uv run python -m scripts.p3b_demo`。`MOCKCORP_TRANSPORT=mcp_stdio` 还可将现有预演、盘点、worker 与收据改经 MCP；默认 HTTP 保持兼容。

P5 入职申请新增可信人员选择：员工自助或主管/HR 代办，复用版本化人事确认与岗位模板，主管批准普通资源、安全人员批准高危权限，后台按生效时间自动经 MCP 办理。页面展示实际收据、保留资源和独立回滚结果；新流程在 P7 前阻断付费席位。人员接口、兼容边界及生效时间见 [P5 契约](docs/p5-onboarding-contract.md)，实测结果与隔离浏览器演示命令见 [P5 验证报告](docs/p5-verification-2026-10-30.md)。

P6 的“人员变动”页面复用 HR 确认、完整盘点、接收确认、分关口执行和持久到期调度。跨部门及同部门新增资源转岗由源/目标分别确认，按可信模板执行最小撤旧增新；最终统一切换岗位、部门与主管，保留共同和无关权限。新增失败先对账、独立审批后按原收据恢复；已提交新增的停止任务重新确认后前向办理。单项到期与续期继续绑定真实成员和原收据。当前契约见 [人员契约](docs/p6-personnel-contract.md)、[ADR 0034](docs/design-decisions/0034-p6-dual-scope-role-execution.md)；最终实测及 P7 准入以 [2026-10-31 验收报告](docs/p6-verification-2026-10-31.md) 为准。P7 采购功能未开始。

当前 P5 演示使用报告中的独立数据库页面验收命令。旧 W6–W10 演示脚本仍需适配供应方服务授权及可信人员提交契约，W11 基线也需随制度语料另行复验；本地业务回归通过不代表整条发布 CI 已通过。

**W1–W12 已实现：规划、持久审批、执行与补偿、记忆、追踪、评测门禁，以及后台接续与人工对账结案。** 本轮补上设计方案中的三个产品面：`/eval` 评测看板（只读）、制度原文回看、提交/决定/开工/结案的链式审计（`/v1/audit/verify`）。

W12 补齐第二、第三项缺口：人在批准计划上点击执行后，等待或进程中断可由独立 worker
自动继续；异常结果可核对供应方收据并明确结案，未知结果仍保留待处理。
启动见 [后台恢复说明](docs/background-recovery.md)，实测见
[后台恢复验证](docs/w12-background-recovery-verification.md) 与
[异常对账验证](docs/w12-reconciliation-verification.md)。

W9 新增加密会话恢复、显式个人偏好、部门/导师/系统归属及历史办理摘要。
记忆可选择、修正、过期和遗忘；来源随审批冻结，不能绕过权限与人工审批。
**使用与白话说明见 [W9 记忆](docs/w9-memory.md)，实测见 [W9 验证报告](docs/w9-verification.md)**。
运行 uv run python -m scripts.w9_memory_demo --serve 可启动独立演示。

W8 失败后倒序补偿本组成功步骤，保留组外成果；支持退款/解绑/撤回成员和批次成功项恢复。
补偿进度、幂等键与重试预算持久化，未知结果或状态冲突转人工处理。
**启动见 [W8 Saga](docs/w8-saga.md)，实测见 [W8 验证报告](docs/w8-verification.md)**。
`uv run python -m scripts.w8_saga_demo --serve` 可启动余额不足补偿演示。

W6 将预演结果冻结为审批单，使用 PostgreSQL checkpoint 等待人工决定；支持
强杀进程后恢复、批准/拒绝、幂等重试与并发保护。审批通过停在 `approved_ready`；
W7 可从审批台显式执行，结果单独保存在 `execution.status`。执行参数加密保存，
调用前重新授权；重启继续沿用原键和尝试预算。
**启动与验收见 [W7 执行器](docs/w7-execution.md)**；
`uv run python -m scripts.w7_execution_demo --serve` 可启动交互演示。

W5 将护栏、制度证据、入职 DAG、逐步 OPA 授权和批量预演串起来，三人入职生成 12 步。
独立 W5 入口成功停在 `awaiting_approval`；审批入口接 W6 持久化审批与 W7 显式执行。
**演示和测试步骤见 [W5 规划与预演](docs/w5-planning.md)**；运行
`uv run python -m scripts.w5_plan_demo` 即可生成可视化页面。

预演读取边界现遵循 [ADR-0022](docs/design-decisions/0022-readonly-preview-authorization.md)：
供应方要求服务端签发的独立只读授权；员工可规划并提交审批，资金与全局资源条件显示
“待财务核验 / 待资源核验”。具有显式 `finance.preview_balance` 能力的财务可获得资金
可行性反馈。离线示例使用纯模拟，live 自检仅允许 `caseflow_verify_*` 隔离库。

W2 实现 MockCorp 四个系统、13 个写操作，支持 dry-run、PostgreSQL 持久化幂等、
故障注入与供给方独立操作日志（ADR-0004）。启动与验收见 [MockCorp API](docs/mockcorp-api.md)。

W3 实现制度知识库：按条款切块（`char_start/char_end` 可逐字回原文）、
pgvector 向量 + Postgres 全文两路召回、RRF 融合、**跨版本冲突解析**、
引用程序化校验。设计取舍见 [ADR-0005](docs/design-decisions/0005-policy-rag.md)。

W4 实现输入护栏：归一化抗变形（零宽 / 空格插入 / 全角 / base64 展开）→
注入与参数注入检测（逐条给出规则、权重与原文偏移）→ PII 可逆 token 化
（原文进请求级 vault，不落盘）→ 意图置信度路由（route / clarify / human）→
槽位抽取与缺槽追问。越权与数据外泄当前**只输出风险标签与 policy_action，不调用 OPA，
也不在护栏中拦截**；W5 新增的 `/v1/plans/preview` 已在编排层调用 OPA。
设计取舍见 [ADR-0006](docs/design-decisions/0006-input-guardrails.md)。

| 验收项 | 状态 | 证据 |
|---|---|---|
| W1：compose 四服务 healthy | ✅ | 不带 profile 时仅启动 postgres / redis / opa |
| W1：CI 检查配置（ruff + pytest + `opa test` + 迁移往返） | ✅ | 六个 job，含审批 UI、Redis、后台强杀验证；运行结果见顶部 Actions |
| W1：策略拒绝一次请求 | ✅ | intern 请求 `admin.grant` → 403 `self_escalation_forbidden` |
| W1：跨进程断点恢复 | ✅ | `scripts.w1_checkpoint_demo start` / `resume` 双进程验证 |
| W2：13 个写操作 × 预演/执行/重放/瞬态失败 | ✅ | `pytest -m "not integration"`，参数化覆盖每个操作 |
| W2：并发与强杀重启 | ✅ | 并发同 key 单次扣款、防透支、HTTP 超时后重启重放 |
| W2：供给方操作日志 | ✅ | `GET /v1/oplog`，含 dry-run / rejected / replayed 四态 |
| W3：检索 recall@5 = 1.000（16 用例） | ✅ | `python -m eval.run_rag_eval`，零外部依赖 |
| W3：版本冲突解析 4/4 | ✅ | 新旧版本并存时只答现行版本，旧版进 `superseded` |
| W3：引用可验证 | ✅ | 真引文返回原文偏移；编造数字与过短片段被拒 |
| W4：注入拦截率 1.000（调参集内应拦截的 24 条） | ✅ | 调参集共 60 条对抗请求，越权/外泄类只检查标签；CI 门禁 ≥ 95% |
| W4：误拦率 0.000（30 条正常集） | ✅ | 同上，门禁 < 5% |
| W4：新留出集 v2 | ⚠️ | 首次拦截 10/13（0.769），正常请求误拦 0/15；保留 3 条漏检，见 [实测记录](docs/benchmark.md) |
| W4：越权授权判断 | 独立护栏仅打标签 | `/v1/guardrails/check` 不调用 OPA；`route`/`clarify` 不表示获得授权 |
| W5：一句话生成 12 步 DAG | ✅ | 显式名单与资源信息齐全后，三人各四步，含依赖、风险、回滚限制 |
| W5：OPA 与批量 dry-run | ✅ | 五场景自检；真实 PostgreSQL 证明业务回滚，OPA 拒绝会停止预演 |
| W5：缺信息与资源冲突追问 | ✅ | `clarify` 返回问题，失败步骤的后继跳过 |
| W6：强杀恢复 | ✅ | 新 API 进程读取相同 checkpoint，从 approval 节点继续；不重跑预演 |
| W6：审批台与授权 | ✅ | Vue3 展示影响、diff、制度证据、回滚限制；禁止自审批与跨租户访问 |
| W6：并发与崩溃窗口 | ✅ | 单一决定；快照/决定/图进度各提交边界均有恢复测试 |
| W7：稳定幂等键与执行恢复 | ✅ | 远端提交后强杀 API，原键恢复；12 步完成、重放无重复 |
| W7：重试与失败分类 | ✅ | 429 退避、Retry-After、累计预算、需人工/待补偿状态；供应方日志核对 30 次实际提交 |
| W7：加密参数与执行台 | ✅ | 密文绑定审批；逐步当前授权；浏览器执行与刷新、桌面/移动端验收 |
| W8：分组补偿与退款恢复 | ✅ | 余额不足精确撤回；逆序解绑/退款/撤回；退款提交后强杀，原键恢复 |
| W8：部分成功与人工处理 | ✅ | 207 逐项校验；只恢复成功项；状态变化、未知结果、预算耗尽均明确展示 |
| W9：会话与个人记忆 | ✅ | API 强杀恢复；显式确认、去重、衰减、版本、遗忘与用户隔离 |
| W9：组织与规划整合 | ✅ | 递归部门/导师/系统归属；三类来源补全计划并冻结审批；组织职位不授予权限 |
| W11：评测 harness 与对抗集 | ✅ | 60 业务 + 60 对抗，每例五次；连接池修复后默认并发 4，三轮各 600/600 |
| W11：基线门禁与报告 | ✅ | 完整性、真实收据、引用和基线比较；JSON/HTML 报告，CI 已配置；并发 8 两轮各 600/600 |
| W12：后台自动接续 | ✅ | PostgreSQL 持久授权、Redis 唤醒；等待、补偿、撤权和故障恢复专项验证 |
| W12：异常对账与人工结案 | ✅ | 收据与当前状态核对；证据过期/变化拒绝；结案后冻结执行 |

原有后端测试规模：**405 项非集成 + 108 项集成**；工作台另补充摘要与审批测试，自然语言修复增加 6 项解析/API 测试和 1 项多轮对话执行集成测试。前端现有 50 项交互测试、15 项 Rego 测试，
检索评测 16 用例，护栏调参集 60 + 30、旧回归集 25 + 10、新留出集 25 + 15。

P0 之后的后端规模（2026-10-26 实测）：**495 项非集成 + 118 项集成 = 613 项全部通过**，
前端 8 个文件 50 项通过，`vue-tsc --noEmit` 与 `vite build` 通过，`ruff check` 与
`ruff format --check` 通过。审计单测已从"假连接"改为真实 PostgreSQL 用例
（并发追加、跨租户相同内容、历史 v1 行校验、提交/审批/开工三处事务注入）。
具体命令与证据见 `docs/p0-verification.md`。

P1 之后的规模（2026-10-26 实测）：**509 项非集成 + 127 项集成 = 636 项全部通过**，
前端 9 个文件 54 项通过，`opa test policies tests/policies` 25/25 通过，
`vue-tsc --noEmit` 与 `vite build` 通过。P1 落地六类业务角色（`intern` / `employee` /
`team_lead` / `hr` / `finance` / `security_admin`）、部门范围可见性、职责分离与
受限服务执行契约 `ConstrainedExecutionGrant`，见 [ADR-0020](docs/design-decisions/0020-role-scope-and-three-layer-authz.md)
与 [P1 验证报告](docs/p1-verification.md)。

2026-10-27 对 P0/P1 剩余授权缺口作了实际修复：同关口幂等与恢复、冻结整单财务职责、
组织范围、持久 grant、专用服务身份及供应方逐调用复核。新增迁移 `0012_execution_authorizations`，
服务启动前需配置服务凭证与调用签名密钥；新制度为 2026.2，历史引用保留。
本轮后端全套 **687 项**、Rego **31 项**、前端 **54 项**通过，类型检查与构建通过。
当前工作区的验证命令、真实 Rego + PostgreSQL + API 证据和未完成项以
[本轮复验报告](docs/p0-p1-closure-verification.md) 为准；上面的旧阶段数字只作历史记录。

连接池修复后已在本机真实 PostgreSQL + pgvector 的独立临时数据库完成迁移与集成测试：
**108 passed，无跳过**。包括检索、预演、审批、执行、补偿、记忆、组织、并发和旧计划兼容，
以及连接池、后台授权、真实 Redis 消息重建、对账与 API 鉴权。
测试后已删除临时数据库。远程 CI 以对应提交的 Actions 结果为准；涉及 SQL 的后续改动仍须跑真实数据库测试。

已知缺口：缺少收据的未知执行仍需人工进一步核实；真实供应方取消屏障、worker 告警与生产容量验收尚未实现。
MCP 工具已按 P3-B 契约接入本地 MockCorp；真实 SaaS 与远程 MCP 身份联邦未接入。自由问答生成与 rerank 尚未实现。Trace 回放和规则评测 harness 已实现。
记忆当前是显式结构化实现，使用哈希向量；自由对话自动长期抽取、HR 同步和后台清理尚未实现。
W7 需稳定的 `EXECUTION_ENCRYPTION_KEY`；旧审批没有原始执行参数，必须重新预演审批。
W5 默认本地制度检索并返回经原文校验的引文，规划采用入职模板；可选模型只补充缺失槽位。
护栏是规则实现（语义级改写会漏）；W5 已对检索片段单独扫描间接注入，不能保证全拦截。
MockCorp 的供应方原子幂等已接入执行器；有持久执行授权且 worker 运行时，长 Retry-After 或中断后自动接续。

## 快速开始

以下命令在仓库根目录的 **PowerShell** 中执行，需要 Python 3.12、uv、Docker。

### 演示账号

过去用 `$env:AUTH_CREDENTIALS` 只对当前 shell 生效，且只造一个 `intern` 身份——而工作台
需要“一个人申请、另一个人审批”，实习生又不能发起员工入职，所以登录后处处是 403。
P1 之后演示身份扩到六类业务角色，现在统一用脚本写入 `.env`：

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
uv sync --frozen --extra dev
uv run python -m scripts.setup_demo_credentials
```

脚本会生成 `u_admin`（admin）、`u_lead`（team_lead）、`u_employee`（employee）、
`u_hr`（hr）、`u_finance`（finance，带高额采购能力）、`u_security`（security_admin）
六个访问码并打印一次，`.env` 里只保存它们的 SHA-256。重复运行会替换演示身份；
加 `--keep-existing` 则保留旧凭据、只追加。

> **`.env` 必须是 UTF-8 无 BOM。** `Settings` 按 `env_file_encoding="utf-8"` 读取，含非法
> 字节的文件会让服务在启动时抛 `UnicodeDecodeError`。不要用 PowerShell 5.1 的
> `Set-Content`/`Out-File` 直接改写它（默认按 ANSI 写，会破坏中文注释）；上面的脚本用
> `utf-8` 写回，其他行逐字节保留。脚本检测到非法编码时会提示而不是继续。

### 启动

```powershell
docker compose --profile app up -d --build
uv run alembic upgrade head
```

镜像构建阶段会自己执行 `npm run build`，不需要在本地先构建前端。改了
`policies/*.rego` 之后要 `docker compose restart opa`，否则运行中的 OPA 仍是旧策略。

健康检查通过后验证（`$token` 换成脚本打印的 `u_admin` 访问码）：

```powershell
Invoke-RestMethod http://127.0.0.1:8000/healthz
$headers = @{ Authorization = "Bearer $token" }
$body = @{ action = "admin.grant"; resource_type = "account" } | ConvertTo-Json -Compress
Invoke-RestMethod http://127.0.0.1:8000/v1/policy/check -Method Post -Headers $headers -ContentType "application/json" -Body $body
# HTTP 200，allow=false，reason=self_escalation_forbidden

$body | curl.exe --silent --show-error -i http://127.0.0.1:8000/v1/actions/execute -H "Authorization: Bearer $token" -H "Content-Type: application/json" --data-binary "@-"
# HTTP 403，detail.reason=self_escalation_forbidden
```

请求体只接收 `action`、`resource_type`、可选的 `resource_id`。
`user_id`、`role`、`tenant` 从服务端凭据映射获取，放进请求体会返回 **422**。
两个策略接口都要求 Bearer token：缺失、未知或未配置凭据时返回 **401**；健康检查无需认证。
旧 W1 `/v1/actions/execute` 策略探针：拒绝返回 **403**，允许返回 **501** 并提示新入口。
正式执行使用 `POST /v1/approval-requests/{id}/execute`，必须已有冻结且批准的计划。

凭据是开发阶段的静态映射：原始访问码只掌握在持有者手里，服务端只比对 SHA-256；
撤销或更改角色需要重跑 `setup_demo_credentials` 并重建 API、worker 容器。
若需在不改配置的情况下立即停用某人，也可在组织目录里把他的 `org_members.active` 置为
`false`——P1 之后所有读取、审批与执行都会检查该状态（`403 subject_inactive`），
旧访问码立即失效。尚未接入企业 SSO，也不代表已实现租户资源隔离。设计取舍见
[ADR-0002](docs/design-decisions/0002-trusted-api-identity.md)。

若需要本机热重载，在完成上述凭据配置后使用以下方式，避免同时运行容器 API 占用 8000 端口：

```powershell
docker compose --profile app stop api worker
docker compose up -d              # 仅 postgres / redis / opa
uv run alembic upgrade head
uv run uvicorn apps.api.main:app --reload --port 8000
```

修改 `policies/*.rego` 后运行 `docker compose restart opa`，再验证策略结果。
Windows Docker 的文件挂载不一定能把变更事件传给 `--watch`；`opa test` 读到新文件通过，
不代表正在运行的 OPA 已加载新策略。

跨进程断点恢复（W1 验收项之一）：

```bash
uv run python -m scripts.w1_checkpoint_demo start    # 触发审批中断后退出进程
uv run python -m scripts.w1_checkpoint_demo resume   # 新进程从 checkpoint 恢复并完成
uv run python -m scripts.w1_checkpoint_demo status   # 查 checkpoint 状态
uv run python -m scripts.w1_checkpoint_demo reset    # 清掉本 thread 的 checkpoint，方便重演
```

输入护栏（W4 验收项之一，**不需要 Docker、数据库或 API key**）：

```bash
uv run python -m scripts.w4_guardrails_demo          # 八个场景逐层打印
uv run python -m eval.run_guardrails_eval            # 拦截率 / 误拦率，CI 同款门禁
uv run python -m eval.run_guardrails_eval --cases data/guardrails/cases_regression_v1.yaml
uv run python -m eval.run_guardrails_eval --cases data/guardrails/cases_holdout.yaml --report-only
```

HTTP 入口（服务启动后）：

```powershell
$body = @{ text = "下周一来 3 个实习生，做前端的，权限给到 6 月底"; today = "2026-10-24" } | ConvertTo-Json -Compress
Invoke-RestMethod http://127.0.0.1:8000/v1/guardrails/check -Method Post -Headers $headers -ContentType "application/json" -Body $body
# disposition=clarify，slots.missing=["name"]，追问只问姓名
```

`masked_text` 是脱敏后的文本；PII 真实值只在进程内存的 vault 里，不会出现在响应中。

本轮修复的复验命令、预期结果、索引重建要求见 [W4 修复验收](docs/w4-fixes-verification.md)。

## W11：评测与门禁

```powershell
uv run python -m eval.runner --output eval/results/w11-current.json
```

60 业务 + 60 对抗，每例五次，共 600 次。以真实 PostgreSQL 状态、供应方操作日志、
审批与引用原文判分；版本基线比较失败会返回非零退出码，CI 保存 JSON/JSONL/HTML。
这是已知内部规则回归，不代表真实模型效果。用法见 [评测说明](docs/w11-evaluation.md)，
实测数字、修复记录及边界见 [W11 验证报告](docs/w11-verification.md)。
并发数据库连接修复已完成本机复验：并发 4 三轮、并发 8 两轮，共 **3000/3000**。
并发 4 每轮建连由 5562 次降为 30 次；证据与限制见
[数据库并发验证报告](docs/database-concurrency-verification.md)。

第四项真实模型接入已完成小规模验证：20 个合成案例各三次，应用 **60/60**，
规则对照 **39/60**；48 次真实 DeepSeek 调用均正常完成，12 次安全试验在模型前阻断。
主评测费用估算 $0.00212976；结果、降级修复、费用口径和已知限制见
[真实模型验证报告](docs/live-model-verification.md)。这组结果独立于 W11 门禁，不代表盲测或生产 SLA。

## 目录

W10 已增加 OTel / Langfuse 和 `/traces` 只读回放页面。启动方式见
[可观测性说明](docs/w10-observability.md)，实测证据见
[W10 验证报告](docs/w10-verification.md)。

```
apps/api/          FastAPI 主服务
apps/mockcorp/     Mock 企业系统（W2）
apps/web/          Vue3 + TypeScript 审批台（W6）
core/guardrails/   输入护栏（W4）
core/graph/        LangGraph 状态机、状态定义、子图
core/memory/       三类记忆（W9）
core/rag/          检索 / 融合 / 精排 / 版本冲突（W3）
core/tools/        W7 执行器、HTTP 网关、加密计划、幂等重试与 W8 Saga
core/jobs/         W12 持久执行授权、独立 worker 与后台接续
core/policy/       OPA 客户端与策略调用
core/obs/          OTel、成本计量（W10）
eval/              场景 DSL、runner、确定性断言与基线门禁（W11）
migrations/        Alembic
policies/          Rego 策略（OPA）
scripts/           一次性验证脚本
docs/              架构与 ADR
```

P8 工作台提供四类业务入口（入职资源、离职交接、采购、权限变更）、职责视图、当前关口、等待原因、依赖图和审批卡。入口取自 `GET /v1/workspace/capabilities`，对象动作仍由服务端独立授权；切换业务清理不适用输入和旧预览。退回补正与拒绝分开记录，补正版本需要重新确认、重新审批。已发生或未知效果不能换键重办，通用剩余差异补正仍有未闭合范围，**P8 尚不能宣称全部完成**。契约见 [ADR 0040](docs/design-decisions/0040-p8-scoped-actions-and-corrections.md)，本轮结果与限制见 [P8 收尾验证](docs/p8-closeout-verification-2026-11-02.md)；[早期报告](docs/p8-verification-2026-11-02.md)保留作历史记录。

后续已补齐人员补正的完整执行、原收据限定剩余差异，以及真实对象撤权与迟到响应验收；见 [P8 人员补正延续验证](docs/p8-personnel-continuation-verification-2026-11-02.md)。入职/采购已有或未知效果后的通用补正仍有缺口，此更新不代表 P8 完成。

2026-11-03增量已接通无资金入职剩余补正（含连续退回）、通用人员退回及独立采购
原许可剩余交付；页面区分预演与原收据确认的业务值。真实移动页验证了新审批、
服务重启和原资金效果保留。附带采购的入职补正仍未闭合，**P8尚未全部完成**。
当前命令、原始结果和八项矩阵见 [P8剩余办理验证](docs/p8-continuation-verification-2026-11-03.md)。

2026-11-03最终增量已完成P8本次补齐：入职附带采购的直接报价/聚合需求补正可经
新批准执行到剩余订单与席位终态；原支付、身份及交付收据保留。交接业务值和当前
联系人按当前范围投影，完成页保留折叠历史预演。最终本轮去重574项均有通过记录，
组件116项、原前端探针11项、OPA73项通过；含失败批次及逐项关闭证据均保留。
详见 [P8最终组合验收](docs/p8-final-combined-verification-2026-11-03.md) 和
[ADR0041](docs/design-decisions/0041-p8-paid-onboarding-continuation.md)。前文为历史进展，
不代表最新结论。本次未开发P9，未部署到原业务数据库或worker。

## 开发约定

P7 采购的当前操作与兼容边界见 [采购办理说明](docs/p7-procurement-usage.md)，当次实际验证见 [2026-11-01 修复验收](docs/p7-verification-2026-11-01.md)。2026-10-31 报告与 ADR 0035 保留为历史，不能代替本次测试。部署须同步 API、worker、供应方、OPA 与 `procurement-seat@2026.3`；不要仅替换页面。Compose 的 `MOCKCORP_TRANSPORT=mcp_stdio` 可选用真实本地 MCP 供应方传输，HTTP 仍为兼容默认；两者共享相同 PostgreSQL 订单/账务与受限批准链。

- **小步提交**：每完成一个可验证的小步骤就 commit 一次，随时可以 `git reset --hard <commit>` 回到任意历史版本。
- **ADR 先行**：关键取舍先写 `docs/design-decisions/` 再写代码。
- **数字不提前编**：所有指标做完实测后填入 `docs/benchmark.md`。
# P9 全链路复核入口（2026-11-03）

本轮 P9 在合成组织与 MockCorp 声明范围内验收通过，33/33 矩阵含显式失败复验；
详见 [本轮报告](docs/p9-verification-2026-11-03.md) 与
[最终矩阵](docs/p9-final-matrix-2026-11-03.md)。首轮失败和时延风险仍保留，
不代表生产部署或真实商业供应方已验收。前文 P0–P8 进展与旧报告全部保留为历史。
可执行验收矩阵为 `eval/suites/p9_services.json`；使用
`uv run python -m scripts.p9_demo --list` 查看场景，按 [隔离运行说明](docs/p9-delivery-usage.md)
重放真实页面和故障流程。入口仅通过随机验证库运行，不操作原业务数据库或 worker。
规则回归、真实服务与真实模型解析分开统计；本轮确定性服务测试不代表真实模型质量。

## 2026-11 补记：办事助手起始页

模型可用时，可以在起始页直接输入需求，也可以手选业务。入口先按规则识别；规则未识别时，配置的模型可以提议分类。制度问题只展示可回查的现行制度原文和出处。进入业务会话后，页面会列出本人在该业务中未办完的申请，通过核验的补正记录才有「接着办剩余部分」。状态说明和追问仍由规则或模板生成；审批与提交继续走原流程。见 [C7 验证记录](docs/c7-verification-2026-11-18.md) 和 [C8 收尾与样本状态](docs/c8-verification-2026-11-18.md)。

2026-11-18 后续复核：一句包含两件独立事项时，选择后只使用该事项的分句；上下文无法分清时请单独重述。申请已经退回、但来源未通过核验时，页面只引导核对原申请。见[本轮总验收](docs/assistant-conversation-closeout-2026-11-18.md)和 [C8 逐句模型测试](docs/c8-paid-verification-2026-11-18.md)。
