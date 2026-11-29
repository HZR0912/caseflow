# CaseFlow 采购对话助手审查与修补交接文档（2026-11-20）

本文档用于在新对话窗口直接承接上一轮对 **CaseFlow 采购对话助手** 的多智能体交叉审查结论、已配置好的 `codex-sol` 协作环境，以及后续分批修补和验收任务。

---

## 1. 交接定位与上游上下文

- **审查日期与范围**：`2026-11-20`（`Asia/Shanghai`）。本次只审**采购对话助手**本身，含它直接依赖的登录身份目录、采购预演、部分交付续办接口及助手与工作台往返衔接；传统采购审批与账本底座仅作为可复用背景核对，入职/离职/转岗流程不纳入本批改造范围。
- **仓库与基线状态**：工作区位于 `D:\AI item\caseflow`，当前在 `main`（领先 `origin/main` 2 个提交）且存在大量 C1–C8 阶段未提交改动。本轮审查全程严格只读，未改动业务代码、未碰演示库、未读取或修改密钥。**下一轮动手改代码前，务必先对现有未提交改动做一次本地提交或切出干净分支。**
- **历史任务与上游文档**（均位于 `caseflow/docs/`）：
  - 前序任务轨迹：`codex://threads/01a1ecad-6c78-74f0-8d92-613d763c3153`（完成 C1–C8 收尾、演示启动及两轮 UAT/产品调研）
  - 综合业务验收报告：[caseflow-full-uat-verification-2026-11-18.md](caseflow-full-uat-verification-2026-11-18.md)（30 项验收：11 通过、12 部分验证、5 失败、2 受阻，演示版不放行）
  - 问答与侧栏设计建议：[assistant-chat-and-side-panel-design-2026-11-18.md](assistant-chat-and-side-panel-design-2026-11-18.md)
  - 产品对标与优化汇报：[caseflow-product-benchmark-2026-11-18.md](caseflow-product-benchmark-2026-11-18.md)
  - 截图逐张判读记录：[assistant-human-uat-findings-2026-11-18.md](assistant-human-uat-findings-2026-11-18.md)
  - 真实模型小样本验证：[c8-paid-verification-2026-11-18.md](c8-paid-verification-2026-11-18.md)

---

## 2. 已就绪的多智能体协作环境（新对话直接复用）

本机已配妥 `codex` CLI 与 Antigravity 全局插件 `codex-sol`，新开任何对话无需重新配置，直接按需调用即可：

1. **终端 CLI 封装与配置**：
   - `C:\Users\PC\AppData\Roaming\npm\codex.ps1` 与 `codex.cmd`：将桌面端内置 `codex-cli 0.169.0-alpha.11.1` 接入用户 `PATH`，并在 `codex.ps1` 中以 `$global:OutputEncoding` 无 BOM UTF-8 转发标准输入管道，确保中文提示词不乱码、不阻塞。
   - `C:\Users\PC\.codex\subagent.config.toml`：固定 `model = "gpt-6.2-sol"`、`model_reasoning_effort = "high"`，通过 `codex exec -p subagent` 叠加在未改动的 `C:\Users\PC\.codex\config.toml`（内含已配好的 `PhuketAI` 提供商与凭证）之上，保持桌面端主模型 `gpt-6.2-astra` 不变。
2. **Antigravity 全局插件 `codex-sol`**（位于 `C:\Users\PC\.gemini\config\plugins\codex-sol\`）：
   - `plugin.json`、`mcp_config.json`：声明零依赖本地 Stdio MCP 服务 `codex_sol`（Antigravity 内挂载名 `codex-sol_codex_sol`）。
   - `server.py`：提供 5 个工具：`codex_sol_start`、`codex_sol_resume`、`codex_sol_review`、`codex_sol_status`、`codex_sol_cancel`。已实测通过 `initialize`（`2025-03-26`）、`ping`、`tools/list`，以及 `start` + `resume` 多轮会话记忆验证（`exit_code=0`）。
   - `agents/gpt-6.2-sol.md`：持久化子智能体定义，已被 `GetAllPlugins` 发现（`isGlobal: true`）。如新对话未自动加载 `codex-sol_codex_sol` 工具，可在自定义插件页 `[codex-sol](customization://codex-sol)` 开关一次触发挂载。
3. **安全红线**：任何排查或编码过程中，严禁读取或输出 `.env`、`C:\Users\PC\.codex\config.toml` 内的凭证原文，严禁操作或重置运行中的演示库，所有写入/故障注入测试必须在随机隔离验证库中运行。

---

## 3. 当前成熟度判断：已达标底座与阻断结论

**总评：采购对话助手当前仅适合受控演示，不能放行给员工日常使用。** 原因在于交互协议与恢复链路存在四个断层，而非底层审批与账本规则不足。

以下底层能力已在隔离测试层验收通过（UAT B01–B05、D01、F04），后续修补必须直接复用，不可推翻重造：
- **审批门槛与策略门禁**：¥5,000（含正好 ¥5,000.00 及多行合并超额）触发主管 + 财务独立双审，非财务退回返回 403（`core/procurement/policy.py:11-50`、`core/procurement/intake.py:474-481`、`core/graph/stages.py:94-149, 1356-1365`、`core/tools/stage_provider.py:37-125`、`policies/authz.rego:120-141, 177-179, 243-283`、`core/graph/corrections.py:121-129, 296-365`）。
- **许可复用、报价校验与执行幂等**：全量复用与缺口新购编译（`core/procurement/intake.py:115-178, 357-472`）、报价过期与改价拦截（`apps/mockcorp/procurement.py:154-186`、`core/procurement/runtime.py:55-110`、`apps/mockcorp/domain.py:210-233`）、审批决定与执行幂等防重（`core/graph/approval_service.py:619-640, 1058-1117`、`core/graph/stages.py:749-879`、`core/tools/execution.py:34-36`、`apps/mockcorp/store.py:337-408`、`apps/mockcorp/service.py:144-153`）、退款独立双审与追加账本（`core/procurement/operations.py:28-78, 197-267`、`core/procurement/refunds.py:36-118`、`apps/mockcorp/domain.py:271-293`）、同事务链式审计（`core/graph/approval_service.py:878-916`、`core/audit/chain.py:65-110, 159-187`）。
- **助手协议防幻觉护栏**：输入密钥/注入拦截（`core/assistant/queries.py:21-25`）、路由枚举与 `can_start` 能力鉴权（`core/assistant/routing.py:141-155, 195-204`、`core/assistant/service.py:179-181, 243-247`）、`StrictModel` 与服务端复制非模型金额/ID（`core/assistant/protocol.py:46-70`、`core/assistant/reasoning.py:32-97, 222-229`、`core/assistant/candidate_links.py:78-171`）、辅助报价标记 `auxiliary_quote_write` 及路由/预算限额（`core/assistant/queries.py:34-65, 226-244, 321-331`、`core/assistant/runs.py:136-278`）、制度 OPA 鉴权与原文区间逐字核验（`apps/api/policies.py:44-57, 104-120`）。
- **前端已有防护**：显式确认以 `confirmation_id` 作提交 `Idempotency-Key`（`apps/web/src/AssistantConversation.vue:669-715, 756-774, 1643-1653`）、`ProcurementAssistant.prepare` 的 `busy` 防重与 `revision_of` 路径（`apps/web/src/ProcurementAssistant.vue:325-461`）、失权清空能力与代次拦截（`apps/web/src/App.vue:359-361, 609-636`）。

---

## 4. 源码级差距清单（经 Neon + `gpt-6.2-sol` 交叉核验）

### 4.1 可用性阻断与失败恢复（P0）
1. **登录目录 `503 identity_directory_unavailable`**：`apps/api/auth.py:57-89` 在 API 进程侧绕过 `apps/api/main.py:61` 已初始化的 `approvals.pool`，每次认证请求均在 `asyncio.to_thread` 中新建同步 `psycopg.connect(approvals.url, connect_timeout=5)`；任何 `psycopg.Error` 均被统一映射为裸码 503。`apps/web/src/App.vue:455-462, 1019` 未映射友好提示直接原样渲染，且失败未清内存中临时 `token`。同时 `apps/api/main.py:184-187` 的 `/healthz` 静态返回 `ok`，无法反映 PG 或目录连通性。
2. **本人采购预演 `503 assistant_procurement_preview_unavailable` 与启动探针漏报**：入职预演在 `apps/api/approvals.py:83-87` 会遵循 `mockcorp_transport=mcp_stdio`，但采购预演在 `core/assistant/adapters.py:108-141` 硬编码走 HTTP `POST /v1/preview`。MockCorp HTTP 内部又存在密钥口径分裂：报价接口（`apps/mockcorp/main.py:287, 311`）读取 `PROVIDER_GRANT_SECRET`（因此报价 200），预演与 `simulate`（`apps/mockcorp/main.py:187, 261`、`apps/mockcorp/authorized_preview.py:98`）却读取默认为空的 `MOCKCORP_PROVIDER_GRANT_SECRET`（`apps/mockcorp/models.py:14-25`），触发 `preview_secret_not_configured` 或 `preview_authorization_invalid`，而两者均不在 `adapters.py:132-137` 白名单内，被 `:139` 统一改写为 `503 assistant_procurement_preview_unavailable`。启动检查 `tests/p9_demo_session.py:73-79` 仅用 `hr` 调报价，`scripts/p9_demo_session.py:45-53` 只查 `/healthz`，漏掉了员工认证与采购预演链。
3. **503 级联 409 全屏清空与 `ApiError` 恢复断层**：`ProcurementAssistant.vue:350-465` 在 `prepare()` 时先发 `POST /turns` 把服务端 `memory_sessions.version` 从 v1 推到 v2 并清空 `current_revision`（`core/assistant/service.py:384-393`），却只在 `POST /proposals` 成功后才 `emit("changed")` 更新父组件。预演 503 后父组件仍停在 v1，用户再发消息即触发 409；`AssistantConversation.vue:494-518, 1344` 的 `run()` 捕获任何异常都清空 `current`、`proposal`、`items` 等全部状态并显示误导性后缀，导致对话区与输入框消失。此外，`App.vue:348-364, 455-462` 丢弃服务端 `body.recovery` 且让网络/非 JSON 异常逃逸 401 全局清理；父子各自持有独立 `busy`（`AssistantConversation.vue:494-496, 1206` vs `ProcurementAssistant.vue:325-327`），缺少会话级单写互斥。

### 4.2 对话路由、只读协议、制度检索与目标投影（P1a）
1. **入口路由无只读出口且不识否定**：`core/assistant/personnel_goal.py:35-46` 仅匹配子串“购买”不识否定，将“我没有要申请购买”归为 `procurement`；`core/assistant/routing.py:30-58, 143, 167` 无只读枚举，用 `SEAT` 正则把查空闲许可兜底归采购，而在“只问 ci-seat 多少钱，不买”时因命中 `多少钱`+`QUESTION_MARKERS` 误送 `policy`（`core/guardrails/intent.py:207, 376-384`）；明确查制度“请查公司制度原文：…采购申请…”则因名词“申请”命中 `ACTION_VERBS`（`intent.py:272-275`）阻断 `forced_policy` 被打回采购；`policy_query.required_any`（`intent.py:237`）缺“批准/谁批/财务/复核”，导致“整单正好五千元需要谁批准”返回 `unknown`。
2. **协议层缺只读终态，空许可与查询失败语义丢失**：`Decision.one_step`（`core/assistant/protocol.py:81-91, 117-179`）要求 `queries` 结束后必须输出办理 `candidate` 或 `questions`。A01 询价被迫返回 `questions=["confirm_business_fields"]` 渲染“核对后生成办理单”；查空许可虽底层返回 `complete=true, items=[]`（`core/assistant/queries.py:232-237`），但 `explain.py:271-291` 仅遍历非空 `items`，空列表零输出且追问“要几席？”，同时 `runs.py:518-534` 未区分“完整查空”“结果截断（`complete=false`）”“工具不可用”和“无权限”。
3. **制度检索无相关性门槛与元分未归一**：`apps/api/policies.py:82-95` 调用 `OfflineIndex.search(top_k=3)`（`core/rag/offline.py:72-76, 130-138`、`core/rag/bm25.py:41-56`、`core/rag/ranking.py:57-63`），只要 `score > 0` 即召回并经 RRF 抹去原分。语料外问句“月球轨道舱花卉摆放制度”靠“公司/制度”等弱泛化二元组凑满 3 条无关条文；“买软件正好五千元，还需要财务签字吗？”因正文写 `500000 分`（`data/policies/procurement-seat@2026.3.md:25`）未做元分归一，被命中虚词“需要”的差旅块排到前面。
4. **用途误提、人员投影丢 `emp` 与 S05 选品被吞**：`protocol.py:97, 305` 甚至在系统提示词示例把商品描述“设计工具”写成用途，`core/assistant/procurement_goal.py:12-16` 仅验子串存在，导致“持续集成工具”被当成用途；`procurement_goal.py:44, 55-66` 强依赖 `display_name`（无确认 HR 记录时 `apps/api/procurement.py:133-148` 省略 `display_name`），把唯一提及的 `emp` 丢弃且写死 `requires_user_selection=True`，经 `explain.py:87-91` 合并输出“请补充缺少的使用人或商品”。S05 目录查空后因第 3 轮 `ProcurementGoal.items` 强制 `min_length=1`（`protocol.py:99`）触发 `model_protocol_invalid`，`model_diagnostics.py:15-33` 漏掉 `procurement_goal` 字段脱敏路径，`runs.py:542-561` 置错后 `explain.py:202-222, 336-344` 跳过 `catalog_empty` 分支，彻底丢掉选品追问。

### 4.3 前端侧栏解耦、模糊数量、裁切与导航（P1a / P2）
1. **表单内嵌与空白右栏**：`AssistantConversation.vue:1143-1221, 1400-1418` 在对话流固定挂载 `<ProcurementAssistant>`，同时右侧 `.assistant-pane`（`assistant.css:31-38, 591-598`）无条件占宽并在无方案时显示虚线空白占位；`ProcurementAssistant.vue:301-304, 525-532` 在修订、失败或缺项时自动展表，终按钮文案仍为泛化的“确认并提交”（`AssistantConversation.vue:1648-1652`）。
2. **模糊数量（“两三个”/“改成两三个”）两条故障路径**：
   - **路径 A（界面不显示追问）**：`AssistantConversation.vue:119-123, 1047` 把采购的 `item/quantity/person` 追问从气泡过滤掉交给子组件 `localAsk`，而 `ProcurementAssistant.vue:101-111, 278-283, 492` 将渲染门控在 `<template v-if="options">` 下；父组件 `busy` 切回时重新挂载子组件，只要 `GET /procurement-options` 晚到，界面就漏掉后端已返回的 `1–5` 选项。
   - **路径 B（猜报价与旧草稿复活）**：`runs.py:483-498` 发 `quote` 前不验精确数量先猜 3 席；`service.py:384-396, 420-452` 不使历史 `facts.procurement_draft` 失活，`propose` 也不校对最新轮是否待澄清；`explain.py:301-305` 扫全历史造成 `self_reference` 泄漏；`ProcurementAssistant.vue:152-277` 的 `restore()` 优先加载旧 1 席草稿，正则 `applyUpdate` 识不出“采购两三个”导致旧生成按钮保持可点，遇到“改成两三个”更会被正则误截成 `两` 席。
3. **桌面裁切、切页丢会话与输入边界**：`assistant.css:6-38, 288-301, 825-855` 在桌面宽屏下锁死 `100dvh; overflow: hidden` 并对起始页用 `column-reverse` 叠 `justify-content: flex-end`，导致溢出内容掉入不可滚底侧被 `.conv-foot` 裁切（键盘焦点可落入不可见按钮，触及 WCAG 2.4.11）。`App.vue:575-578, 681-700, 1050-1056` 与 `workspace-route.ts:18-69` 切换界面写死 `#/assistant` 无 ID 路由，工作台往返丢失当前会话。`AssistantConversation.vue:1253, 1350` 硬设 `maxlength="4000"` 静默截断（对比后端 `core/assistant/contracts.py:15-18`）；`:1020-1031` 将调用计数和模型名直接混在主正文。

### 4.4 部分交付续办、未知态与人工结案、动作语义（P1b / P2）
1. **1/3 部分交付返回 `remaining=[]` 与续办断层**：`core/procurement/intake.py:115-157, 273-278` 只为已分配席位生成 `bind_seat` 步骤，未分配的 2 席无计划步骤；`core/procurement/delivery.py:158-217` 能算出 `expected=3, delivered=1`，但 `core/assistant/unfinished.py:26-60, 122-124, 175-188` 只扫未成功 `plan_steps` 算出 `remaining=[]`，且 `core/assistant/followup.py:139` 把已保留项 `revision_scope` 错曝为 `remaining`。此外 `AssistantConversation.vue:65, 948-967` 与 `ProcurementAssistant.vue:152-221, 376-413` 未消费结构化剩余行，仅回读旧草稿并按 SKU `.find()` 首个订单；多笔复用订单补正在 `operations.py:157-194` 与 `intake.py:336-337` 也会碰撞。
2. **人工结案未同步与未知态清除时机**：`unfinished.py:118-120` 未查 `reconciliation_resolutions`，`business_projection.py:227` 未识 `manual_case_closed`，导致人工结案的阻断单仍滞留未办完卡。`stages.py:1244-1259` 遇到 `receipt_missing` 即清除 `outcome_unknown`，需补迟到提交与终止核对并发的竞态测试验证。
3. **动作语义与角色三态分裂**：撤回（`approvals.py:289-290`）、审批退回补正（`corrections.py:190`）与修订替换（`operations.py:381-383`）均落为 `status='cancelled'`，`followup.py:46-47, 144-151, 211-219` 对多类停止态一律只给 `review_remaining` 并丢弃 `reason`/`gate_id`；`delivery.py:166` 将退款成功记成 `delivered`；`business_projection.py:165-255` 未拆出审批/付款/交付三态，非退款单 `original_paid_cents` 口径与 `BusinessSummary.vue:18` 并行；`ProcurementWorkspace.vue:1117-1144` 与 `RequestDetail.vue:511-514, 692-702` 的详情与取消条件分裂。

---

## 5. 跨层统一最小契约（P0 / P1a / P1b 直接对齐实施）

1. **契约 A｜起始页只读咨询与统一动作枚举**：
   - `Routing` 新增 `kind="inquiry"`（`topic: "directory_price" | "reusable_license" | "policy"`），纯咨询不创建办理会话。
   - 新增无 `sid` 统一只读咨询入口（如 `POST /v1/assistant/inquiries`），按助手权限独立鉴权并复用目录/许可/制度服务：目录价不发 `quote`，空许可只返 SKU 可用数不露 `order_id`，响应明确五态 `found | empty | incomplete | unavailable | denied`。
   - 统一后端输出状态：`next_action = "none" | "ask" | "open_draft" | "generate_proposal" | "review_proposal"`；办理态附带 `requirement_state = { source_version, quantity_status: "missing"|"ambiguous"|"exact", draft_status: "none"|"current"|"superseded", ask? }`。
2. **契约 B｜`ApiError` 与会话级版本恢复**：
   - 前端 `ApiError` 保留 `recovery` 与网络/非 JSON 分类，确定性非 JSON 401 同样清全局，登录 503 清未验证 `token`。
   - 写操作收敛为会话级单写互斥锁：`POST /turns` 成功即同步父组件 `version` 与草稿快照（校验 `sessionId`/代际/版本单调性），503/断网保留输入按原键恢复，409 只读拉取经用户核对后才发新请求；服务端对已鉴权 409/503 附带 `current_version` 与 `current_revision`（401/403/404/410 失权绝不附带）。
3. **契约 C｜服务端单一口径与禁客户端推导**：
   - 删除 `ProcurementAssistant.vue:152-277` 全部客户端文本推导（`applyUpdate`、默认 1 席、关键词/姓名串匹配、`self_reference` 自动选人、旧草稿优先）。
   - 服务端 `/turns` 锁内维护澄清与草稿失活，拒绝未经校验的任意 `facts.procurement_draft`，并在 `POST /proposals` 预演前与锁内同时核验 `source_version`、无未决澄清与字段绑定。
4. **契约 D｜结构化 `continuation.remaining_lines[]`**：
   - 由服务端基于原需求、原订单与已核验收据（`revisions.py:36-124`）派生 `continuation = { source_request_id, correction_id, source_version, remaining_lines: [{ line_ref, item_id, remaining_quantity, fulfillment, existing_order_ref?, verified_assignee_ids, assignees_needed }] }`，同时供给未办完卡片、右侧续办编辑器和工作台。
   - 首期仅对每 SKU 唯一可证原订单自动预填并锁 `reuse_order_id`（0 新扣款、复用原审批分级）；多原订单、收据异常、未知回执、已人工结案或已有后继一律退回只读原单核对。

---

## 6. 交叉复核明确的架构红线（驳回与 YAGNI 边界）

- **不把 `receipt_missing` 强改为永久未知**：`core/tools/gateway.py:344-354` 已证实 `receipt_missing` 对应供应方 HTTP 200 `status="missing"`，不同于网络异常的 `receipt_unconfirmed`；应补“迟到提交与终止核对并发”竞态测试验证，不破坏正常缺失判定。
- **不在起始页用前端拼旧接口**：`apps/api/procurement.py:101` `/catalog` 无采购 `admit`，`:308` `/available-licenses` 缺助手范围校验且露 `order_id`，必须走独立只读入口；也不为起始页纯问答强扩会话内 `Decision.one_step`。
- **不另建引擎、不做首期超前功能**：沿用现有审批与 `ProcurementAssistant` 组件迁移右侧栏，不接回旧占位 `AssistantShell.vue`；不开放模型自由解释制度；同 SKU 多原订单自动拆单补正、200 条列表 SQL 游标分页（先复现再做）、通知优先级分区与跨渠道催办全部后置或按批次排期。

---

## 7. 分批修补路线图、前端测试影响与验收闸门

| 批次 | 前置依赖 | 最小修补范围 | 可证伪验收闸门 |
|---|---|---|---|
| **P0：可用性与无损恢复** | 切出干净基线 | `auth.py:57` 复用 `approvals.pool` + 脱敏日志；登录 503 映射与清 `token`；`adapters.py:108-141` 对齐 `mockcorp_transport` 与 MockCorp 密钥口径；`tests/p9_demo_session.py` 升级为员工认证 + 本人 1 席 ¥55.00 预演探针；`App.vue:ApiError` 保留 `recovery`/非 JSON 401 清理 + 会话级单写锁、`/turns` 即时同步版本、409/503 不清屏恢复及服务端返回 `current_version`。 | 双干净上下文 `emp`/`lead` 稳定登录；目录中断/错码/停用可辨；员工新会话生成 `ci-seat×1/emp/¥55.00` 待确认单且 MockCorp 0 订单/0 扣款；隔离注入 v1→v2 后预演 503、断网、双标签操作，零清屏、零版本回退、零重复写。 |
| **P1a：咨询/办理解耦、按需右侧栏、模糊数量与制度** | P0 | 路由否定识别与 `kind="inquiry"` + 无 `sid` 统一只读入口（五态）；制度意图修正 + BM25 相关性门槛/元分归一；用途与人员投影（禁商品描述作用途、认明确提及的唯一授权 `person_id`）及 S05 修复；`runs.py:483` 报价前精确数量闸门 + `requirement_state` + `/proposals` 锁内防绕过 + 删前端 `applyUpdate`；采购追问移回气泡与 `options` 解耦，删内联表单，默认单栏，显式「开始办理采购」按需开右栏，终按钮改「提交采购申请」；`assistant.css` 改正向流与焦点回归，工作台往返保留当前身份会话 ID。 | A01/A04/F03 原句及近义句 0 办理会话、0 `quote`、无关制度 0 假命中、「正好五千元」首位命中 `procurement-seat@2026.3#002` 且逐字回源；新会话和旧 1 席草稿下测“采购两三个”“改成两三个”仅出就地选项、0 猜测报价、旧按钮不可点且直 POST 旧草稿被拒；S03–S05/A4 通过；1366×768、1920×991、900×700 与 390px 可读全末行与脚注，工作台往返不丢会话。 |
| **P1b：1/3 部分交付续办、未知态与动作语义** | P0 + P1a | 统一 `continuation.remaining_lines[]` 供未办完卡、续办侧栏与工作台消费（仅单订单自动预填并锁 `reuse_order_id`）；`unfinished.py` 查 `reconciliation_resolutions` 过滤已人工结案单；补 `receipt_missing` 迟到提交竞态测试；分离撤回/退回/修订/退款状态、`allowed_actions` 与审批/付款/交付三态，退款不称 `delivered`，统一工作台与详情页原单入口和取消资格。 | X4 1/3 部分交付单经财务退回后，续办卡明确列出剩余 2 席（接收人待核），点续办自动预填，补 2 名合规人走原单完成且核对仅增 2 条绑定收据、0 新订单、0 新扣款、¥5,000 双审不退化；人工结案后原单不滞留未办完卡；多订单/未知回执/收据异常降级只读核对。 |
| **P2：边界体验与规模治理** | P1a + P1b | 移除静默 `maxlength=4000` 改明示计数与超限拦截；诊断计数收进折叠区（保留 `test_model`）；S02 无动作商品名轻量引导；`candidate_ids` 最小暴露；390px 独立表单视图真人复测；复现 >200 条漏项后再补 SQL 分页与多原订单自动补正契约。 | 4001 字明示拦截零截断发送；正文无调用计数噪音；390px 登录后读写与返回位置通过真人验收。 |

### 前端测试 `apps/web/tests/` 影响清单（共 36 个 TS 文件）
- **需按新 UI 契约同步更新断言（12 个，保留权限/顺序/幂等核心断言）**：`assistant-fallback.test.ts`、`assistant-mixed-step.test.ts`、`assistant-suggestion.test.ts`、`assistant-choices.test.ts`、`assistant-start.test.ts`、`assistant-explain.test.ts`、`d3-assistant.test.ts`、`d2-assistant.test.ts`、`assistant-send-confirm.test.ts`、`d4-procurement.test.ts`、`assistant-unfinished.test.ts`、`procurement.test.ts`。
- **原样保留回归护栏（23 个测试 + `capability-fixture.ts`）**：`approval`、`asset-operations`、`assets`、`conversation`、`correction`、`d1-workspace`、`d5-onboarding`、`d6-personnel`、`d7-workspace`、`d8-followup`、`dag`、`evidence`、`field-errors`、`memory`、`p8-cache-races`、`p8-timeline-races`、`p8-workspace`、`personnel`、`recovery`、`roles`、`stages`、`traces`、`workspace`（另在 `d1-workspace.test.ts` 旁补工作台往返保留会话 ID 用例）。
- **必补验证场景**：只读询价/空库存/失败/无关制度零写零开栏；三种“两三个”上下文（含 `options` 延迟到达与旧 1 席禁用）；v1→v2 后 503/409/断网与登录 503 恢复；4001 字拦截与会话级写互斥；四分辨率滚到底与焦点回归；¥5,000 待财务零效果与 1/3 部分交付剩余 2 席完整链路。

---

## 8. 未核实边界与新对话直接开工指令

### 未核实边界（必须在对应批次实测闭合）
1. 本轮全程未执行测试或真浏览器，上述修补与验收闸门均待实施后实测。
2. 两类 503 在此前演示现场的精确触发源（例如 PG 容器退出 vs 建连超时、以及运行中进程的实际环境变量配置）尚需 P0 运行时日志核实。
3. `receipt_missing` 在迟到提交并发时的竞态行为，以及 390px 窄屏登录后的表单操作与返回位置，尚需隔离测试与真人实机验证。

### 新对话直接开工提示词（可整段复制）

> 请先阅读 `D:\AI item\caseflow\docs\procurement-assistant-audit-handoff-2026-11-20.md`，理解 CaseFlow 采购对话助手的审查结论、跨层契约和分批路线图。先帮我检查 `git status` 并处理现有未提交改动以固定安全基线（不要擅自 reset 或读 `.env`/密钥），然后按路线图 **P0 批次**开始实施：解决登录 503、本人采购预演 503、演示启动探针盲区以及 503 后 409 清屏恢复问题，核心修改可委派 `gpt-6.2-sol` 协同实现与交叉审查，并在隔离环境中跑通 P0 全部验收闸门后向我汇报。
