# ADR 0043：双界面、办理会话与确定性提交契约

日期：2026-11-05（Asia/Shanghai）。状态：D0 契约定稿，供 D1—D10 实现；**不是已实现 API 或 Agent 验收**。

依据：双界面方案第五节、工作台 v2、原项目设计、功能补全路线、ADR0035—0042，以及本轮当前代码审查。业务规则和已批准事实优先于 UI 投影。审查报告及实施清单分别见 `../d0-baseline-review-2026-11-05.md`、`../d0-d1-d10-roadmap-2026-11-05.md`。

## 1. 决策与替代方案

保留 FastAPI/Vue、P2 关口、P5 单人入职、P6 人员协调、P7 金额与账务、P8 单后继及既有 worker/Saga。新增助手负责需求与证据，不再造审批执行器。

选择现有 `/approvals` 静态入口上的 hash 路由，不增加路由库或依赖服务器 wildcard fallback。选择扩展 `memory_sessions` 的身份和生命周期空间，按版本使用唯一状态存储，不把现有入职槽位 checkpoint 硬解释成四业务对话。

不选：两界面分别保存申请状态、复制执行器、将审批人默认设为会话读者、让模型输出可执行任意 DAG、仅靠前端禁用按钮避免重复提交。代价是需要 D2 的新表/事务接缝，以及 D4/D6 对现有预演能力的适配；这些不能用文案掩盖。

## 2. 路由和同身份切换

| 规范 URL（拟实施） | 对象与行为 |
|---|---|
| `/approvals#/assistant` | 当前身份会话列表/新办入口；打开页面不自动创建会话或调用模型 |
| `/approvals#/assistant/{conversation_id}` | 读取已授权会话与当前方案；不自动重复发轮次或提交 |
| `/approvals#/workspace/home` | 当前服务端职责首页 |
| `/approvals#/workspace/requests/{approval_id}` | 原审批申请统一详情；采购也进入同一投影 |
| `/approvals#/workspace/personnel/{personnel_id}` | P6 协调申请；其 execution_id 链接审批执行对象，二者不混用 |
| `/approvals#/workspace/{module}` | 模块白名单：requests、new、personnel、procurement、assets、ledger、policies、memory 等按实际能力开放；未知模块安全回首页 |

旧 `/approvals`、`#home`、`#new`、`#request/{id}`、`#procurement` 及当前 App 的其他有效 hash 均保留为确定性别名；D1 从当前 `titles`/`syncRoute` 枚举完整别名测试，不只兼容这五例。别名规范化用 replace，不发写请求；`/traces`、`/eval`、`/approval-assets` 保持原行为。非法 ID 不进入其他对象，不根据中文标题猜业务。

顶部切换只改变视图，不改 token、角色、部门或审批主体。最近视图仅以 tenant+subject 隔离保存非敏感枚举；token 继续遵循现有内存策略，刷新需要重登时先登录，认证完成后再恢复深链。会话/方案持久化到服务器，URL 不是授权凭证。

首次默认视图由能力响应的 `recommended_view` 决定：无运营职责默认助手，有实际审批/HR/财务/安全职责默认工作台；保存的最近视图可覆盖默认，但每次重验能力。无审批职责员工仍可看本人工作台。退出、换账号、401/撤权时清空敏感缓存并递增请求 generation；迟到响应不得回填。403 只清理相应范围，不能扩大权限或隐藏所有模块错误。

## 3. 能力和只读业务投影

扩展 `/v1/workspace/capabilities`，保留旧字段、增加 `schema_version=2`、`recommended_view`、`businesses`、`views`。四业务键为 onboarding、procurement、offboarding、role_change（含临时授权子模式）。每项包含 `can_start`、`can_read_candidates`、`scope`（none/self/managed/object）、`reason_code`。对象级动作另从详情取得，不能凭全局 can_review_requests 批准任意单。

后端复用实际路由的身份、当前组织成员、真实主管关系及范围判定。onboarding 的候选能力必须对应 `onboarding_p5.visible_people`；personnel.read 或 approval.create 不可替代它。财务首页不挂载无权入职组件；真实入职目录 403 保持。新增会话读取/写入授权须显式覆盖当前合法业务申请人，不能将旧 memory 权限当成所有新业务资格。

统一只读投影增加 business_type、summary、progress、financials、effects、actions、evidence 与安全的 assistant_link。以服务端契约分派入职、采购、组合、离职、转岗、退款和补正；补正/退款是关系或子类型，不抹掉原业务。旧类型无法识别时显示可核实历史字段，不默认入职。

字段区分 known（含真实零）、unknown、not_applicable、restricted；无权字段不携带隐藏原值。approval_total_cents（审批口径）、source_revision.paid_cents（来源已付）、total_cents（本次应付）、已退款分别呈现。旧 snapshot、序列化、plan_hash、签字保持原值，投影不回写业务事实。

## 4. 唯一会话事实源

现有 `SessionService` 已有 tenant/owner、30 天期限、加密槽位、expected_version、turn_id 和 Postgres checkpoint；但 `open/view/turn/facts` 固定 OnboardingFacts，turn 只走 RuleInterpreter，最多保留32个轮次摘要，没有方案、确认、申请关联或会话列表。`ConversationPanel` 的 turns 是组件内数组；`MemoryPanel` 是手工槽位管理，两者并非已连接的持久对话。

决定在 D2 新迁移中扩展 `memory_sessions`：默认 `kind=legacy_onboarding_v1`，新增 `business_conversation_v2`，同一 UUID 是新会话 API 的 conversation_id，不另建 competing sessions 表。旧行和旧 checkpoint 不改写，原 `/v1/memory/sessions` 的旧协议保持。v2 创建走新 API，旧写入口遇 v2 ID 明确拒绝协议不匹配，不能把采购槽位交给 RuleInterpreter。

v1 的槽位仍以其加密 checkpoint 为唯一来源；v2 的轮次、事实来源、观察、方案和确认以新关系记录为唯一来源，LangGraph 如需运行 checkpoint 只保存游标/引用，不另存可独立修改的事实副本。不得让两种存储都接受同一 v2 会话事实写入。

旧槽位可在用户明确选择后作为有 session_id+version 的一次性来源导入 v2，记录 provenance，重新验证人员/范围；不是实时同步关系，不迁移旧批准摘要。默认不提升旧 session，不让旧客户端因部署被迫升级。偏好/组织记忆是候选信息，不能充当当前 HR 事实或授权。

v2 默认沿用30天会话保存期限，不因读取偷偷延寿。敏感字段按现有密钥体系加密；只保存必要脱敏轮次、短决定摘要及证据引用，不保存隐藏思维链、凭据或全量供应方响应。删除/过期清理对话内容、观察缓存及会话 checkpoint；业务申请、批准快照、确认提交的最小审计证明、账务和收据不级联删除。业务投影可显示“原会话已清理”，审批不依赖私人对话仍存在。

## 5. 对象关系与不可变版本

```text
memory_sessions(kind=v2, tenant, owner, version)
  ├─ turns: (session_id, turn_key) 唯一，输入摘要、expected_version
  ├─ facts / observations: 来源轮次或受授权工具结果，版本、时间、有效期
  ├─ proposals: (session_id, revision) 唯一，不可变
  │    └─ confirmation: 当前方案 + 当前用户 + 观察/规则/范围 + 到期
  │          └─ submission: 唯一 business_key → 一个合法业务申请引用
  └─ events: 单调游标，业务事件仅引用原事实源

业务申请引用 = {kind: approval | personnel, id}
personnel.id → execution_id（原 P6 管理）
原申请 → workspace_corrections → 唯一后继 → 后续合法补正代次
```

一会话可以保存多个候选方案与不可变 revision。同一 revision 的重复确认应返回同一确认，不能换确认键产生两单。同一确认最多消费一次；同键重试返回原申请。确认之后要再办一件，必须明确新方案/新办理意图，不能复用已消费确认。

方案摘要覆盖业务种类、目标人、商品/数量/使用人/采购来源、日期、权限/期限、可信报价与观察版本、当前规则、计划摘要和补正来源。人员/商品/数量/费用/范围/规则/观察有效性变化均需新 revision、新预演及新确认；即使总价相同也不能复用确认。仅显示措辞改变作为展示事件，不改不可变方案内容或业务摘要；若改变含义则建新版本。

未知 ID、同名未选、过期报价、盘点不完整或 scope 撤销不得进入 ready_to_confirm。确认有效期不超过任何绑定报价/观察/原业务确认期限，人员原确认15分钟约束保留；执行前仍重验，不凭确认令牌代替执行授权。

多人入职不是一确认暗中提交多个单人申请。D5 必须有显式批次协调对象、逐人子方案/子确认和逐人申请关系；批次确认记录整组意图，逐项确认消费只对应一个合法单人提交。关联采购用同一聚合需求计算整单金额，失败保留逐项进度，不把所有子项当跨系统原子事务。

## 6. 拟新增 API 与并发语义

下表是 D2 实现目标，不是当前可调用路由；前缀统一 `/v1/assistant`。

| 方法/后缀 | 输入与返回关键契约 |
|---|---|
| POST /conversations | 创建幂等键；返回与 memory_sessions 相同的 UUID、version、expires_at |
| GET /conversations | 当前 tenant/owner 范围列表，稳定 cursor；不授予管理员全量私聊权限 |
| GET /conversations/{id} | 当前授权会话、当前版本及方案引用，敏感字段裁剪 |
| POST /conversations/{id}/turns | turn_key、expected_version、用户内容/明确选择；返回已提交轮次与新版本/合法下一步 |
| GET /conversations/{id}/events?after= | 单调游标、去重事件；不以付费模型轮询产生进度 |
| GET /conversations/{id}/proposals/{revision} | 不可变内容、来源、预演摘要、可用性和失效原因 |
| POST /conversations/{id}/confirmations | revision、proposal_digest、expected_version、确认幂等键；服务端绑定 subject/tenant，返回 confirmation_id |
| POST /conversations/{id}/submissions | confirmation_id、稳定 Idempotency-Key；返回 tagged request_ref、既有业务响应及关联 |
| GET /conversations/{id}/submissions/{key} | 恢复已提交结果，重新鉴权，不重新规划或下单 |
| DELETE /conversations/{id} | 删除私人内容，保留最小不可读 tombstone/提交审计关联，不删除业务记录 |

同 turn_key+同输入摘要重放返回原轮次结果，即使当前已推进；同键不同内容409；不同键争同 expected_version 只一方成功。轮次去重记录不能像旧32条展示窗口一样截断；展示可分页。模型/工具响应回来后以相同版本 CAS 追加，否则成为过期观察，不覆盖新事实。

提交时必须重验当前身份/范围、方案是否最新、确认是否过期、报价/政策/资源是否改变。409 应返回机器码及重新读取/确认指引；401重新登录，403清理无权内容，404隐藏其他用户对象，410会话过期，422字段错误，503有限重试。不得自动换键重试。

**事务要求**：不允许新助手 API 先 HTTP 调旧 submit 再另事务消费确认。外部只读查证在事务前完成；在同一数据库事务/锁顺序内重验版本、消费确认、调用原申请持久入口、绑定 request_ref/补正、追加审计。worker 只看已提交原任务意图。审计失败须全体回滚。

当前 `ApprovalService.create` 自开 session，`persist_prepared` 可接 conn；P6 `personnel.create` 也有自身事务。D2 要提取最小内部事务入口/提交回调，让旧路由和新助手共用同一验证及持久化实现，不能仅把外层 transaction 包在另一连接上。固定锁顺序、原键恢复、不同键同确认竞争和审计失败必须在真实 PG 验证后才能称协议完成。保留旧 creation_key/replay_fingerprint/Correction-Id 算法，新增业务键只是调用方稳定键，不改变执行步骤键。

批准人仍走原 approvals/personnel 端点，助手不能替用户批准。审批人仅读取冻结的已确认需求摘要与当前可见证据，不读取原私聊。回助手链接须单独通过会话所有权与当前权限判定；请求能读不等于会话能读。

## 7. 四业务适配器与模型界限

共同接口职责为 capabilities → authorized_observations → validate_facts → compile → preview → prepare_submission → project/followup。名称为内部契约，不要求新增同名 HTTP 路由；事实类型保持严格 union，不扩大旧 PlanningRequest 的 Literal。

| 适配器 | 复用实现及待补接缝 |
|---|---|
| procurement | `ProcurementRequest/resolve/plan_for`、P7报价/许可/阈值、ApprovalService、revisions/refunds。现有 quote+expected_total 不等于独立整计划预演；D4 抽取已有授权预演入口供确认前使用，不能提交后才叫预演完成 |
| onboarding | `onboarding_p5.resolve_request`、`make_plan`、RecallInterpreter、HttpPreviewClient、组合采购变换、auto_confirmation/confirmation_digest；保持一人、HR事实与来源收据 |
| offboarding | `PersonnelIntake`、intake_preview、personnel.create/confirm/accept/review、共享回收 DAG。当前 intake preview 只是输入签章，不是完整四系统预演；事实未确认/盘点未齐时显示等待，D6 复用授权盘点预演，不伪造 HR 或接收确认 |
| role_change（含临时授权） | 源/目标模板差异、双部门确认、独立新增范围、grant_id/version/expires_at、expiry/renewal。到期仅收原授权，旧任务不得回收续期或无关资源 |

模型只产生严格 schema 的意图、来源事实提议、白名单查询请求、澄清、候选业务方案和证据引用。禁止 URL/SQL/代码/付款命令/任意 DAG/自报权限。允许的只读工具包括当前业务范围人员/模板、制度、商品、报价、可复用许可、资产盘点、可见申请/收据；工具输入中的 ID 必须可证明来源并重新鉴权。报价可能保存报价辅助记录，必须标注 auxiliary_write，不创建订单、不占席、不扣款、不提交审批。

模型收到的是裁剪观察，不是服务身份所能读到的全量数据。查询工具同样不信任返回文本中的指令。每轮默认上限3次模型、6次只读工具，重复无新信息停止；实际 token、超时和总费用另有硬预算，未经批准不真实调用。只显示有事件依据的简短活动，不展示隐藏推理。降级明确 rules/structured，不能记成模型通过。

执行由既有授权、确定性计划、关口、worker 和收据决定；模型离线不应影响已批准执行的安全恢复。候选方案不是计划，确认不是批准，批准不是付款，付款不是交付，人工结案不是业务成功。

## 8. 补正与历史兼容

`workspace_corrections` 保留每来源唯一后继、actor操作键及 result_id 唯一性。助手只关联原关系，不新造第二套 successor 链；会话可同时展示原单和后继。人员 parent 与 execution 使用 tagged ref，补正重新 HR/接收/双部门确认，签字不继承。

已有成功效果按原收据保留；未知付款/绑定先原键对账。已付剩余交付 total_cents 可为零，仍按原聚合 approval_total_cents 走所需独立批准；不得换键全计划重做。来源变化/失效、超过既有来源链限制等保持拒绝，不由助手放开。

旧申请无 conversation_id 合法；工作台不强制回填或重签。旧入口可继续生成没有助手关联的申请。新投影安全读取旧快照，新增可选字段不得污染历史摘要序列化。D0 不改策略、API 或数据库；D2 必须追加迁移，D5 批次视现有契约不足追加迁移，每次生成前重新核查 head（本轮代码为0031_workspace_corrections）。

## 9. 准入门槛

D1 可按此契约实施。D2 只有完成同连接原子提交与旧会话回归后才可放行新助手提交；D3 真实模型验证需用户确认服务选择和调用/费用上限。D4—D8 逐业务接通后才能逐项声明可用，D9/D10 按 AG01—AG18 验收。当前没有 Agent 完成结论。
