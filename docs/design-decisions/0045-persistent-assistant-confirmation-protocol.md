# ADR 0045：D2 持久会话、不可变方案与原子提交

日期：2026-11-05。承接 ADR0043/0044；范围仅 D2。验证明细见 `../d2-verification-2026-11-05.md`。这不是 Agent 完成声明。

## 唯一事实源与兼容

迁移前实查 head 为 `0031_workspace_corrections`；追加 `0032_assistant_conversations`，不改历史迁移。扩展同一 `memory_sessions.id`，默认 `legacy_onboarding_v1`；新会话为 `business_conversation_v2`。旧行、旧加密 checkpoint、旧申请无需改写。

复用 SessionService 的身份绑定加密及密钥；不复用其固定 OnboardingFacts/RuleInterpreter/checkpoint 状态机。v2 轮次、来源、方案、确认、关联和事件只在新关系表保存；没有第二套可修改的 v2 checkpoint 或浏览器业务缓存。旧 `/v1/memory/sessions` 遇 v2 ID 返回协议不匹配 409，新入口也拒绝 v1 ID；旧入口本身保持可用。

新增表为 `assistant_turns`、`assistant_proposals`、`assistant_confirmations`、`assistant_submissions`、`assistant_events`。原 `workspace_corrections` 继续承担唯一后继关系，不另造补正链。业务引用始终区分 `{kind: approval|personnel, id}`，不把 P6 execution_id 当成协调申请 ID。

## 所有权、范围和保存期限

读取、轮次、方案、事件和确认均要求 tenant+owner 匹配、身份活跃及当前具体业务 can_start。HR/管理员/审批人没有私聊旁路。会话还绑定 subject、组织成员、主管范围及组织版本摘要。组织/身份范围变化后，无法可靠逐句裁剪的历史私聊整体拒读 403，列表不返回它；创建新会话重新查证。此策略保守：不相关的组织版本更新也可能要求新建会话。已提交业务仍按原业务对象权限读取；忘记私聊不要求仍有原业务创建权，但要求当前组织成员有效。

沿用 30 天固定期限，读取不延寿。轮次先屏蔽邮箱/电话等已知 PII，拒绝明显凭据；业务所必需的结构化标识、原确认令牌和供应方报价凭证保存在身份绑定的加密方案里，不输出给模型，也不作为通用认证凭据。请求自由文本脱敏后进入原编译器；不保存隐藏思维链。可信观察保存为经过类型校验的原业务上下文、版本和时间，不保存整个 HTTP 响应；原始签章不出现在公共方案投影。

DELETE 和过期清理删除轮次、方案、确认、观察及私人事件，保留不可读内容的会话墓碑、最小提交证明以及原业务记录。已提交证明不外键依赖可删除的确认内容。审计、签字、账务、收据、申请和补正关系不级联删除。worker 每 60 秒最多清理 100 个过期会话；GET/list 也清理当前所有者的过期内容。worker/数据库停机期间内容不可经 API 读取，物理清理在服务恢复后继续。

## 版本和确认

轮次要求 UUID `turn_key` 和 `expected_version`。同键同输入返回原轮次版本；同键不同输入 409；不同键争同版本只接受一个。去重记录保存到会话清理，不随最近 50 轮的展示窗口裁掉。创建键、方案键同样支持严格重放。事件游标在持有会话行锁的事务中单调增加。

新增方案要求 UUID `proposal_key` 和预期会话版本；事务外完成原授权查询/预演，再锁会话、CAS、在同连接内重验业务范围并追加 revision。数据库触发器禁止方案 UPDATE。方案绑定业务、规范化需求、补正来源、可信观察摘要和来源轮次；保存历史内容、相邻版本变化字段、观察变化标记和历史引用。数量、人员、商品、来源、新报价、规则或授权变化不能重用旧确认。

每个新用户轮次都使 current_revision 失效，这是 D2 的保守语义：包括“好/继续”，只保存文字，不触发提交。纯展示措辞变化不写业务状态、不产生 revision；进入请求字段的措辞变化按新需求处理，必须生成新方案。展示翻译/日期格式不改变历史方案摘要。

确认要求显式 revision、proposal_digest、expected_version、confirmation_key；绑定当前完整身份、不可变方案摘要、可信观察摘要及其有效期。同 revision 只有一个确认，不同确认键不能制造第二份可消费确认。确认不增加会话 version（没有修改需求），会追加 event_cursor；轮次和方案创建才推进 version。确认有效期不超过会话、方案、原 P5/P6 确认和报价的最短期限。服务端重新查证而非延长旧确认。

## 单事务与原键恢复

锁顺序为助手会话锁/行锁 → 原业务锁及原业务内部锁 → 原审计链。`ApprovalService.on_connection` 是仅在已初始化服务、活动事务中可用的内部视图：复用原 connection/create/persist_prepared、P6 create、P8 bind/complete_submission，不发 HTTP 自调用，不复制执行器。原调用方不绑定连接时保持原行为。绑定模式在外事务提交前不推进独立 checkpoint；原 worker/读取从提交后的原业务事实恢复。

同一 PostgreSQL 事务内重验确认和身份、调用原提交入口、记录唯一确认消费/申请引用、追加事件与审计。任何原业务或助手审计失败回滚整组，包括补正后继绑定。`assistant_submissions.confirmation_id` 唯一；同确认换提交键 409。同提交键恢复已提交结果时先返回原证明并重验原申请读权，不重新报价/规划/下单。

客户端 Idempotency-Key 保存在提交证明；传入原业务的稳定 UUID 由命名空间、会话 ID 和客户端键派生，避免与旧入口相同键意外碰撞。原业务 creation_key、replay_fingerprint、Correction-Id 及执行步骤键算法不变。页面使用服务端持久 confirmation_id 作稳定客户端提交键，刷新后仍为原键。POST 丢响应可 GET 原键恢复，即使会话内容已清理，最小证明仍可在当前业务权限内返回。

## API 与页面

前缀 `/v1/assistant/conversations`：POST/GET 列表，GET/DELETE `/{id}`，POST `/{id}/turns`，POST `/{id}/proposals`，GET `/{id}/proposals/{revision}`，POST `/{id}/confirmations`，POST `/{id}/submissions`，GET `/{id}/submissions/{key}`，GET `/{id}/events?after=&limit=`。UUID 路径/键、严格输入 schema；422 不回显适配器的原始敏感输入。错误保留 `detail` 机器码并附 recovery 操作指引，禁止自动更换幂等键。列表 cursor 为稳定 UUID 次序；会话返回最近 50 轮及全部历史方案引用，不将展示窗口当成去重期限。

`/approvals#/assistant/{id}` 从服务端恢复，页面关闭/换身份/导航后旧响应不能回填；未登录仍按 D1 先认证。没有 localStorage/sessionStorage 业务状态。可保存四业务会话；离职/转岗提供明确字段输入、版本历史、确认、提交及原申请跳转。采购和入职的结构化协议也接通原服务；它们的助手交互式业务编辑留到 D4/D5，页面可恢复 API 已保存的方案，原办理入口继续可用。

适配器边界：P5 使用原 HR 事实、确定性规划和原预演/确认；P6 是办理输入确认，尚非全系统盘点预演；P7 是供应方报价及当前范围/阈值核验，明确 full_plan_preview_ready=false。四业务都继续原批准/执行；新增确认不是批准。D2 入口明确禁用真实模型，即使本机配置存在；D3 才接受受约束的模型循环。

## 下一阶段

D3 使用这里的 turn/version、事实来源和事件协议，禁止另起会话真相。模型返回后仍需相同 CAS；无明确预算不得真实调用。D4—D6 增加具体业务查询/字段交互和原预演适配，不放宽本协议或原权限。D7/D8 完成面向用户的跨业务投影与跟进，不改已提交摘要。
