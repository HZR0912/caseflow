# P3-B MCP 与阶段资产工具契约

日期：2026-10-28；2026-10-29 增量修复见 ADR-0026。当前验收状态以 `p3-incremental-fix-verification-2026-10-29.md` 为准，旧报告不能替代本次复验。

## 可用边界

沿用 P2 的 foundation/access 两关、LangGraph checkpoint、PostgreSQL 任务、业务事件、审计链、服务执行身份和 cf7 幂等键。新增 `asset_operations_v1` 是限定的资产动作申请，不是完整离职/转岗/共享回收流程。历史 v1 申请仍需显式 execute；历史已批准申请不会自动开工。旧计划摘要、审批快照和收据不重写。

P3-A 的 `usable_for_destructive_execution=false` 保持不变。完整快照只为新申请提供来源事实；执行还必须有新的冻结计划、对应关口批准、当前身份/OPA 以及供应方条件校验。部分快照、漏页或任一系统未完整时不能提交此模式。

## 实际协议与配置

固定官方 Python SDK `mcp==1.28.0`，`uv.lock` 固定传递依赖。SDK 的 stdio 传输可跨独立进程执行 initialize → list_tools → call_tool，适合当前本地 MockCorp，无需增加网络服务或把用户访问码发往新公网端点。本轮不接真实 SaaS、SSO 或远程 MCP OAuth。

实现依据：[官方 Python SDK v1.28.0 README](https://github.com/modelcontextprotocol/python-sdk/blob/v1.28.0/README.md) 及其链接的 [stdio 客户端](https://github.com/modelcontextprotocol/python-sdk/blob/v1.28.0/docs/client.md)、[Low-Level Server 与结构化输出](https://github.com/modelcontextprotocol/python-sdk/blob/v1.28.0/docs/low-level-server.md)。固定本项目已验证的 v1 API，不自动追随主分支或切换 v2。逐调用进程隔离的代价是启动/发现延迟；远程常驻连接与连接池需要另行评估主体隔离和当前资格更新。

客户端 `core/tools/mcp_gateway.py`，服务端 `apps/mockcorp/mcp_server.py`；每次调用创建独立 Python 服务端进程，连接生命周期不跨主体复用。客户端检查发现的输入/输出 schema 与共享注册一致，校验 JSON Schema；SDK 服务端再次校验输入和结构化输出。应用继续校验 InventoryPage、预演完整性和工具成功收据。

工具参数只包含领域输入。服务身份、调用签名、幂等键、dry_run 模式在可信进程连接环境中传递；工具参数不能声明自己的身份/tenant/批准范围。`CASEFLOW_MCP_SETTINGS` 包含服务器配置与密钥，只能由可信宿主传给子进程，不能输出到日志、浏览器、模型或报告。stdio 本身不授予业务权限。

默认既有 HTTP 配置保持兼容。`MOCKCORP_TRANSPORT=mcp_stdio` 使现有规划预演、四系统盘点、后台工具及收据读取通过 MCP。新资产模式即使未配置该选项也强制选择 MCP。原 HTTP 读取复用相同领域/只读签名检查；新增资产写动作没有额外 HTTP 写路由。历史工具仍受原逐调用签名、当前主体和批准事实校验。

assets.manage 管理面要求显式能力、当前组织范围、expected_version 与事务审计。仅允许首次 Owner 登记，且重查当前人员、映射、保护、接收资格和真实成员关系；既有 Owner 集合及完整性变化返回 `asset_owner_change_requires_approved_operation`，必须走批准工具。职责观察不能改变实际权限；账号既有 Identity 关联不得原地换绑。登记不允许改变/删除既有会话、登记新 revoked 会话，或宣称订阅取消/到期、续费关闭；这些事实需要供应方效果证据，现有登记不提供该执行能力。初始化和观察更新在审计中有不同 mode/source，不冒充正式工具收据。本期没有提供人工 Owner 修复或 SaaS 权威导入旁路。

可重复的隔离演示：

```powershell
cd 'D:\AI item\caseflow'
uv sync --extra dev
uv run python -m scripts.p3b_demo
```

演示调用实际 API、真实 OPA/PostgreSQL、MCP 独立供应方进程并检查业务资源和正式收据；只创建与清理本次 `caseflow_verify_*` 库。配置文件中的演示库不迁移、不降级。OPA 需要指定安装版本真实二进制，不能用策略替身。

服务端命令为 `uv run python -m apps.mockcorp.mcp_server`，由 SDK `StdioServerParameters` 启动并通过 stdin/stdout 通信。直接启动不会呈现 HTTP 网页。可信宿主必须设置 `CASEFLOW_MCP_SETTINGS` 与 `CASEFLOW_MCP_BEARER`，写调用还需要 `CASEFLOW_MCP_AUTHORIZATION` 和 `CASEFLOW_MCP_IDEMPOTENCY_KEY`。工作进程已自动提供这些值。CLI 普通用户无签名仍不能调用写工具。

## 白名单与业务语义

共享输入来源：`core/assets/operations.py`，原工具来源 `apps/mockcorp/preview.py::SCHEMAS`。新增工具同时进入 Plan Operation、参数校验、OPA、网关、供应方和收据契约。MCP 共发现 22 个工具：新增 11 个资产动作、原七个计划工具以及 `inventory.page`、`plan.preview`、`execution.receipt`、`saga.compensate`。不暴露任意 SQL、全租户 state 或通用数据库修改。

| 新增工具 | 条件与实际效果 |
|---|---|
| code.transfer_owner | 第一关；显式 Owner 中替换指定账号；接收人必须当前有效、有资格、同部门且已有仓库成员资格。Owner 不等于 admin 权限 |
| ticket.transfer_assignee | 第一关；单张 open 工单从指定账号转给有效、有接收资格的同部门账号 |
| code.revoke_member | 第二关安全审批；删除指定成员；仍承担 Owner 职责则拒绝，包含并发和历史补偿路径 |
| code.adjust_permission | 第二关安全审批；指定成员调整为 read/write，不支持通过该工具授予 admin；Owner 先有效过户 |
| money.unbind_seat | 第二关财务审批；原绑定变 inactive，增加可用池，不退款、不取消订阅、不修改余额 |
| money.rebind_seat | 第二关财务审批；原绑定改绑给有效接收人，原 ID 保留；原子重查容量、退款事实与重复绑定 |
| identity.soft_disable | 第二关安全审批；身份与邮箱变 inactive，登记会话改 revoked；仍有 Owner 职责或保护账号时拒绝 |
| identity/code/ticket/money.restore_asset | 第二关独立批准；绑定已成功收据与实际后版本，检查每个受影响对象内容及版本后反向修改。拒绝恢复另一恢复动作或无实际变化的收据 |

全部新动作单次只选择一个明确资源，不支持 destructive batch、通配符或自动推断回收 DAG。相同申请可以包含多个明确步骤，但两个阶段都必须非空。第二阶段 Money 与非 Money 动作不能混合，以免单个签字替代不同职责；本期尚未增加第三关/多能力联合签字。第一关主管确认职责交接，第二位安全/财务审批人分别确认其业务动作，沿用禁止自审批、跨关口重复签字和无候选人阻塞。

Money 动作还要求来源盘点主体具有 `finance.preview_balance`，快照范围中的 `financial_feedback=true` 必须仍然有效；财务审批不能替代这一来源读取资格。普通员工仍可提交本人范围内的非资金资产流程，不能借本模式读取席位容量或总账，也不能仅增加一位财务签字就扩大原快照权限。单一专员因系统职责不能取得四系统完整快照时，本模式保持阻塞；本期没有提供跨主体合并盘点或联合签字产品。

`saga.compensate` 仅适配旧 v1 流程已有的来源收据补偿，不替代上表的新恢复原语。HTTP/MCP 共享 compensation_headers 构造和供应方 validate_provider_call，验证成功来源、原键、持久 Saga 意图与当前资格。历史权限名 money.unbind_seat 只有在此来源上下文中可用；旧 grant 直调新资产工具仍被 MCP 服务端拒绝。v2 grant 不包含自动补偿，不能以该工具绕过第二关或自动重新启用身份。

## API、状态与版本

| API | 输入/结果 |
|---|---|
| POST /v1/assets/operations/preview | AssetWorkflowRequest(actions)；只接受白名单动作及来源快照。服务端核对原主体仍可读取的完整快照、目标/来源账号、资源版本、保护事实；生成冻结计划与确认凭据。结果 pending_stage_review，不能显示成供应方条件预演已通过 |
| POST /v1/assets/operations | 原动作 + auto_execute=true + 确认摘要/凭据 + Idempotency-Key；复用 ApprovalService.create，事务内保存申请/两关/自动意图/任务/审计/事件 |
| 原申请详情/decision/events/cancel | 沿用 P2；提交后第一关挂起，批准自动执行；第一阶段完成第二关再次挂起；独立批准后自动完成，无 execute |
| GET /v1/assets/operations/{request_id}/effects | 每次重查申请可见性、目标盘点范围、系统职责及财务能力，返回已提交效果的收据、前后状态和版本 |

动作输入绑定 snapshot_id/person_id/resource_id/expected_version/source_account_id；过户还绑定 receiver_account_id。服务端另外读取接收账号版本、映射声明、资格及对应身份摘要，冻结为 receiver_version；客户端给出的版本不一致则拒绝。关口 ResourceVersionBinding 使用 P3-A 的带类型资源 ID，绑定来源快照、系统、状态摘要、观察时间与预期版本。参数摘要覆盖这些字段，客户端不能换目标、账号、金额或版本。

整份计划摘要包含两阶段，但每个 grant 的 steps/allowed_operations/resource_bindings 仅包含当前关口。供应方从持久关口加载 grant 与原计划，核对 cf7 原键、依赖成功、当前身份、当前范围、OPA、批准事实、期限及撤销状态。旧整单 grant、未来阶段、任意重签参数均拒绝。恢复和重启不延长首次 grant 的期限。

每次供应方事务按登记锁 → tenant 状态行锁排序；复用 `PostgresStore.transact`。版本/Owner/接收资格/保护/容量检查、业务修改、效果证据、正式收据和 oplog 同事务。dry_run 使用同一条件检查后回滚业务和正式收据，只保留尝试日志；dry_run 不预留资源，正式写仍重查版本与不变量。

写调用先校验当前授权，再查幂等收据；同键重放不能绕过撤权、过期或已经关闭的关口。有效办理窗口内同键同参返回原结果，关口完成后不再接受该关写调用；已知效果可通过授权 effects 读取，未知效果使用下述独立 execution.receipt 核对，不靠再次写入探测结果。

## 恢复、撤销和未知结果

迁移 `0015_asset_operation_evidence` 新增成功效果证据。前状态、实际后状态、各对象实际版本及后状态摘要与原正式收据绑定。资源被外部修改（包括 ABA 版本变化）、容量不足、接收资格失效、授权撤销时不能用旧快照覆盖。原始 source_request_id 必须当前可读且来源收据与资源/人员/系统一致。恢复作为新批准动作执行，不复用停用人员个人 token，也不自动回滚/重新启用身份。

普通动作的 expected_version 来自 P3-A 资源观察摘要。收据的 after_version 则是本次 effects（包含各对象 after_revision）的规范摘要，是恢复原语专用的后状态证据版本，不能拿它替代下一次普通动作所需的新盘点版本。恢复逐个比较实际内容与 after_revision；内容发生 ABA 也不能覆盖。

Identity 恢复可在新的安全批准下恢复本次变更的 active 字段；已 revoked 会话仍保持 revoked，不复活原会话。`POST /v1/identity/sessions/verify` 只验证当前主体明确映射的 MockCorp 登记会话，要求身份 active、会话 active 且未过期；它不代表真实企业 SSO 登录或企业会话终止。

提交后响应丢失：执行日志在发起前持久标记 unknown；恢复先通过 `execution.receipt` 查原 cf7 键，成功则确认一次实际效果，不重新调用写工具。收据读取允许在写授权失效后确认已发生效果，但不能续签写授权或读取任意收据。在途撤销可能与一次已通过供应方校验的调用竞争；保留最终收据事实并阻断下一步，不能把已发生效果改成未执行。

## 当前边界

ADR-0026 补充：同一申请共用一个完整来源快照，重复操作同一类型资源在写入前拒绝；这类组合需要新计划和批准。连续独立账号封禁从原快照推导期望范围，仅接受本申请、同快照、冻结步骤与正式成功收据共同证明的 sessions/version 变化，同时检查实际用户/邮箱内容与版本；其余外部变化继续阻断。冻结快照、计划、grant、cf7 键与期限不改写。

Identity 恢复与其他第二阶段动作组合暂不支持，在任何写入前返回 `asset_identity_restore_requires_separate_plan`；应提交独立恢复申请，再重新盘点与批准后续动作，不能用旧摘要授权新范围。

恢复的 source_account_id 必须等于原冻结成功步骤的来源；迁移 0016 新效果与正式收据同时保存实际账号、Identity ID、人员、部门、映射版本。准备、阶段验证与供应方事务共享解析规则，并重新校验全部实际恢复对象当前资格；新的关口摘要还绑定这些对象的当前版本。合法同键重放重查当前资格后返回成功收据，不把自身已确认效果当成外部修改。旧 NULL 绑定证据只在原冻结快照/步骤与收据足够明确时重建，歧义保持阻塞，原记录不回填。

没有真实 SaaS/企业 SSO、远程 MCP 身份联邦、完整离职接管、多阶段联合财务/安全审批、P4 Undo of Revoke 编排或 P7 采购预算。本期工具和只读快照不得作为这些功能已完成的证据。是否完成原 P3、能否进入 P4，以本轮实测报告逐项判断。


## 2026-10-29 父实例证据补充（ADR-0028）

成功工具在同一事务中将实际父实例 `(tenant,collection,resource_id,generation)` 保存到
效果与正式收据。恢复同时核对历史父实例和当前范围/版本；原父证据缺失时返回
`asset_restore_parent_identity_unproven`，不从当前查询回填历史。旧NULL账号绑定和老摘要
兼容不能豁免该检查。0017只新增字段，不改历史收据、摘要或计划。
仅含父版本的旧摘要可继续用于新写入；旧九字段/四字段摘要没有冻结父版本，返回
`asset_restore_frozen_parent_version_unproven`，要求新盘点与新计划独立批准。已成功效果
仍可凭原收据对账，这不产生新的写授权。

准备版本是本次批准基线，原generation是历史实例身份，二者不互相替代。普通属性更新
保留generation；删除后持久重建递增。最终grant签发、供应方接收预检和写事务各自重验；
批准不是资源锁定。组织服务与供应方按同一租户资产锁串行，实际写仍核对冻结state_digest。
验证覆盖与P4准入仅以p3-remaining-acceptance-2026-10-29.md最新结果为准。
