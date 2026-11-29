# P2 双关口自动办理与 P3 共用阶段契约

日期：2026-10-28。实现决策见 ADR-0023；运行证据及是否通过以 `p2-verification.md` 为准。

## 当前可用范围

沿用入职规划、只读预演、ApprovalService、PostgreSQL checkpointer、ExecutionService、BackgroundJobs、HTTP 网关和 MockCorp。新模式支持现有 `identity.create_user/create_mailbox` → `code.invite_member/ticket.create_ticket`，第一阶段需要部门主管确认真实用人需求，第二阶段由另一位安全审批人确认仓库访问范围。第二阶段工单依赖账号及仓库成员成功。不新增付费采购、离职、资产回收或工具种类。

旧请求 workflow_version=1：提交 → 整单审批 → approved_ready → 显式 execute。历史已经批准的请求不会自动创建新任务；其 snapshot、plan_hash、审计链和 cf7 收据保持原样。

新请求 workflow_version=2：用户先预演，再显式勾选自动办理并确认；提交 → foundation 挂起 → 合格主管决定 → queued → worker 执行账号/邮箱 → access 再次挂起 → 独立安全审批人决定 → worker 开通仓库权限和工单 → succeeded。浏览器关闭不影响推进，页面每 15 秒刷新详情和事件，不发送 execute。

## 申请与关口状态

| 对象 | 持久状态与转换 | 恢复来源 |
|---|---|---|
| approval_requests | submitted → awaiting_approval/pending_assignment → queued → running → 下一关等待或 succeeded | 冻结 snapshot/执行密文、auto_intent、current_gate、workflow_version |
| approval_gates | pending → approved → running → completed；决定拒绝为 rejected | 冻结 contract/contract_digest、唯一决定、首次签封 credential、issued_at/expires_at/revoked_at |
| execution_runs | 每步 not_started → running（outcome_unknown）→ succeeded；可退避或阻塞；stage_completed 不代表整单完成 | 原 cf7 key、尝试预算、原参数和供应方结果 ID、收据核对 |
| background_jobs | queued/running/waiting → completed/blocked | PostgreSQL 待办，Redis 仅传唤醒 ID；等待关口时 due_at 为期限，不忙等占用 worker |
| workflow_events | 请求内游标单调，event_key 去重，与对应状态同事务追加 | 独立于 OTel 的持久业务事件 |

整单拒绝、取消、过期、授权撤销、计划变化或业务错误停止后续阶段；已经成功的步骤不改成“未执行”。最小模式不自动运行整单 Saga，也不自动撤销其他阶段。异常后阻塞，由有权限人员核对实际效果；本轮不提供重新签字续期、原地改计划、阶段重开或自动人工结案操作。重新规划需新申请，不能重复已发生效果。

批准后撤销个人角色/凭据、目录停用、部门/资源范围不再合法、OPA 拒绝均停止下一写入。已完成阶段是历史事实，不因其签字人后来离职而擦除；新阶段只使用本阶段批准事实与原请求自动办理授权。本模式要求申请人仍有效，不声称支持离职员工停用后的接管。

## API 增量

1. `POST /v1/plans/preview` 保持原只读授权，成功时额外返回 `confirmation_digest` 和有执行密钥时的 `auto_confirmation`。后者为服务器签封、15 分钟有效的确认凭证，绑定 subject、tenant、原始输入和真实执行计划，客户端不可自己声明范围。
2. `POST /v1/approval-requests` 显式提供 `auto_execute=true`、`confirmed_plan_digest`、`auto_confirmation` 才进入 v2。默认字段不序列化，旧输入幂等哈希不变。普通员工能完成预演和提交，不需要财务/admin 权限；非付费限定范围以外的模式返回 409。旧创建 key 同输入返回原申请，不重新发授权。
3. 原决定接口 `/v1/approval-requests/{id}/decision` 增加 v2 必填 `gate_id`。plan_hash、operation_id、decision、reason 均绑定本关。重试重新校验当前资格，但不追加签字、事件、任务或审计；不同 payload、不同 operation_id 与赢家冲突。两个关口不能复用 operation_id；同一人不能签两关。
4. 详情新增 workflow_version/current_gate/gates/candidate_ids/can_decide/waiting_reason。无候选显示 pending_assignment，无 admin 降级。目录修复后动态候选恢复，审批仍重新检查。详情状态取业务库；checkpoint 只按已提交事实修复。旧 API 字段继续保留。
5. `GET /v1/approval-requests/{id}/events?after=0&limit=100`，limit 最大 200，返回 items/next_cursor/has_more。事件含 id/request_id/gate_id/step_id/actor/status/created_at/summary。当前身份和统一申请范围每次重查，跨范围 404，目录停用 403。不使用“最新 100 条申请列表”判断详情资格。
6. `POST /v1/approval-requests/{id}/cancel`，申请人或具备 recovery.authorize 且在申请范围内者可取消。采用短事务行锁，不等待长时间工具调用；追加取消事件和审计。重复取消无重复事件。已进入供应方授权检查的在途调用可能成功，随后按收据承认事实，并停止下一步。
7. 原 execute 对 v2 返回 409 stage_workflow_runs_automatically。recover 仅在当前授权下重建数据库扫描待办，不制造第二次签字或更新有效期。

## 授权与 P3 契约

`ConstrainedExecutionGrant` 沿用原加密封装，v2 purpose 为 constrained_execution_v2；增加 plan_version=2、gate_id、stage_id、contract_digest、resource_bindings、quote_bindings。plan_version=2 标识本轮冻结计划契约；不支持同申请原地修订，实际版本身份由 request_id + plan_hash 唯一确定。P3 不得把客户端传来的版本当作可信观察。

```json
{
  "tenant": "trusted-tenant", "request_id": "request-uuid", "plan_version": 2,
  "plan_hash": "sha256-of-frozen-snapshot", "gate_id": "access", "stage_id": "access",
  "ordinal": 2,
  "steps": {
    "p1_invite": {"operation": "code.invite_member", "arguments_digest": "sha256-of-declared-arguments"},
    "p1_ticket": {"operation": "ticket.create_ticket", "arguments_digest": "sha256-of-declared-arguments"}
  },
  "required_capabilities": ["security_admin.approve"],
  "candidate_scope": {"department_id": "front", "exclude_requester": true, "exclude_prior_approvers": true},
  "pass_condition": "one_current_qualified_independent_approver",
  "expires_at": "request-deadline-rfc3339", "resource_bindings": {}, "quote_bindings": {}
}
```

上例为关口 contract，规范 JSON 摘要是 grant 的 contract_digest。批准时一次签封，保存批准主体、原自动办理主体及来源；有效期不超过提交时期限，重启不延长。网关只为本阶段所列步骤签发短期调用授权，签名额外携带 plan_version/gate_id/stage_id/contract_digest 和实际解析参数摘要。供应方独立加载批准事实、原计划与执行依赖，重验目录、当前 OPA、撤销和期限，校验实际参数和原 cf7 key。旧整单 grant 不能调用 v2，v2 不含自动补偿白名单，也不能使用未来关口步骤。

P3 沿用上述字段与签名域，必须从可信盘点/报价填入：

- `resource_bindings`：按步骤 ID 索引（P3-B 落地契约），每项包含 system、resource_id、version、snapshot_id、observed_at、state_digest、条件更新要求 expected_version；工具实际提交时比较该版本。P2 限定入职模式的空映射表示**未做版本核验**，不是任意版本可用。P3-B 资产模式必须提供本阶段每个步骤的绑定。
- `quote_bindings`：按 quote_id 索引，包含供应方标识、报价版本/摘要、currency、数量、单位分与总金额、valid_until。当前限定模式无财务操作，映射为空。P3 若引入报价条件，必须实现可信来源与提交条件核验；本轮没有采购/预算能力。
- 盘点不完整、资源版本变化、报价到期时停止未执行步骤并要求重新评估/新批准，不能通过重签原 grant 抹去冲突。
- MCP 适配必须复用同一套域服务、授权校验和幂等键，不能将旧 HTTP 变成绕过阶段契约的备用入口。

`POST /v1/execution-receipts` 是新增受限服务只读入口，仅接受签名绑定的申请/关口/未知步骤/原 key，返回 committed/missing 和结果 ID，不返回原始资源或余额。它使用独立短期 execution.receipt 权限，在写授权过期、撤销或取消后仍可确认已经发生的事实；不续期写授权、不写正式收据。供应方读取与提交按现有租户状态行锁串行。无收据且写授权仍合法才可用原 key 继续；未知或证据不可用则退避/阻塞，禁止盲目补偿。

## 事务、崩溃与兼容

提交行、关口、自动意图、初始任务、业务事件和审计同事务；每次决定与本关 grant、任务、业务事件和审计同事务；每次执行日志更新与业务事件同事务。事件游标分配受请求专用事务锁保护，包含不使用长执行锁的取消，避免较小游标晚提交后被客户端漏读。

checkpoint 是这些已提交事实的投影。两个审批 interrupt 中间用 stage_result interrupt 等待真实持久执行事实，节点只验证和消费结果，不产生外部副作用。worker 先修复 checkpoint，只有停在当前阶段结果节点、该关有效且前置步骤成功才执行。决定提交后进程退出没有唤醒，下一次 PostgreSQL 扫描仍可接续。工具提交后响应丢失先查收据，继续使用原稳定 key；取消/撤权不能把已提交效果伪装成未发生。候选查询后的等待状态与任务停放在短事务内锁行重查，不能覆盖并发取消。

新增 0013，0011/0012 不变。降级在存在 v2 申请时显式拒绝，要求先做有意的数据归档；不会偷偷删除新申请或改写成旧流程。所有本轮迁移往返只在新建 caseflow_verify_* 数据库执行。

## 可重复演示

开发环境具备 PostgreSQL、OPA 1.4.2 与已有 uv 依赖后：

```sh
uv run python -m scripts.p2_demo
uv run python -m scripts.p2_demo --faults
uv run python -m scripts.verify_integration tests/test_stage_workflow_integration.py -q --tb=short
```

演示脚本复用真实联动测试场景，实际创建、迁移并删除独立验证库；合成成员和资源通过既有组织/供应方业务服务建立。成功链路核对四个真实资源/收据；拒绝场景核对未获准调用为零；faults 模式强杀四个独立进程窗口并重启扫描恢复。API 与供应方采用 ASGITransport，OPA 是真实 HTTP 进程，不是 TCP 全链路或真实 SaaS 演示。额外联动测试使用真实 Redis/arq 重建丢失的唤醒并自动执行两个阶段。

交互页面：在对话模式生成非付费入职计划，勾选限定自动办理；由主管登录批准 foundation，再由另一位安全审批人批准 access。原 worker 持续运行时无需另点 execute。页面展示阶段卡、已发生效果、当前责任人和持久业务时间线；无组织/无候选需先维护合法目录和职责，不能改成 admin 演示。
