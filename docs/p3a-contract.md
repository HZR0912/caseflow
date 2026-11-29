# P3-A 资产事实与受限盘点契约

日期：2026-10-28。范围仅限显式资产模型、只读盘点和最小页面；不实现 MCP、回收 DAG、过户、撤权、解绑、封禁或退款。

2026-10-29 管理边界补充（ADR-0026）：首次 Owner 登记须核对当前人员、映射、资格、保护与真实成员关系；已生效 Owner 集合/完整性不得通过登记修改，统一走阶段批准工具。登记不得用会话状态修改或订阅取消/续费关闭声明冒充执行成功；既有 Identity 关联的原地换绑明确拒绝。职责、费用观察不授予实际权限，不修改余额，不产生正式执行收据。旧数据原样读取，来源歧义继续未知。

## 用户流程与权限

已登录用户从侧栏“资产盘点”选择服务端返回的人员，点击“开始只读盘点”。四系统并发读取，各系统串行完整分页；页面每 3 秒读取持久快照。刷新页面读取本人最新快照。每次读取重新检查当前目录、职责、范围和主体摘要；权限或映射变化后旧快照拒绝读取并清除页面缓存。

员工和实习生仅可盘点本人，不能任意查询同部门同事。主管、admin 仍受实际部门及子部门范围约束。HR 对他人仅 Identity，security 仅 Identity/Code/Ticket，finance 仅 Money；多角色取合法职责的并集。本人可读自身四系统绑定事实。费用、订阅金额和席位池容量还需 finance/admin 角色与显式 `finance.preview_balance` 能力；不提供总账余额。

账号/映射/保护/Owner/订阅事实管理要求 security/admin 角色、`assets.manage` 能力和实际组织范围；admin 无该能力也不能管理。能力由服务端凭证配置，API 不接受客户端自报身份或范围。管理不是供应方业务工具执行，不产生正式工具幂等收据，管理变更与审计同事务并用 expected_version 防止覆盖。

## 模型和旧数据

新增迁移 `0014_asset_inventory`，不修改 0013 及之前迁移。

| 表/事实 | 定位和语义 |
|---|---|
| mockcorp_accounts | tenant/system/external_id 唯一；显式 identity_user_id；personnel/service/emergency/unknown；保护标记、接收资格、会话事实及其完整性 |
| asset_account_links | tenant/system/external_id/person_id；confirmed/disputed/retired；一人多账号、多人员冲突声明；不按姓名关联 |
| asset_mapping_coverage | 有权管理者显式 confirmed_none 或 unknown，带版本与审计；仅无活动映射时允许确认无账号，新映射与该事实冲突时保持不完整 |
| mockcorp_asset_metadata | Code Owner/共同 Owner/职责，Money 许可、订阅/续费/费用归属；与原 JSON 业务资源分开但引用稳定资源 ID |
| mockcorp_resource_versions | 对原业务资源的新增、更新、删除记录版本及墓碑；检测分页期间删除、重建与内容变化 |
| asset_inventory_snapshots | 主体、目标、完整 scope、各系统结果和分页进度、时间；原始全租户 state 不进入快照 |

旧业务 JSON、plan_hash、审批快照、工具收据和审计链不重写。旧资源只建立版本观察起点，**不自动补造账号关联、Owner、订阅、会话**。缺失、争议、多人员确认、来源身份缺失均是明确未知状态。冲突账号仍保留注册信息及保护原因，不读取歧义身份的业务资产。非人员/未知账号强制保护。

Owner 是显式职责，不由成员 admin 权限推断；唯一 Owner 与共同 Owner 使用同一 owner_account_ids 契约。Ticket 保留项目、负责人、open/closed 和 unfinished，未知状态不猜测。Money 分别返回 user_binding 与 license，明确 `binding_is_refund=false`、`pool_return_is_cancellation=false`；未确认未来费用或订阅时标记未知。会话为 MockCorp 显式登记的观察事实，状态 active/revoked/unknown；不声称实际 SaaS 会话已被验证或撤销。

## API 与共享工具 schema

单一来源为 `core/assets/contracts.py`，HTTP、域服务以及将来的 MCP 适配共同使用，不另写领域算法。

| API | 契约 |
|---|---|
| GET /v1/assets/subjects | 按当前主体范围在 SQL 截断前过滤，最多 200 人，超量 complete=false |
| PUT /v1/assets/accounts | AccountWrite；显式来源 ID、账号类别、保护、接收资格、会话，expected_version=0 表示新增 |
| PUT /v1/assets/mappings | MappingWrite；多声明冲突显式保存，禁止越部门关联 |
| PUT /v1/assets/coverage | CoverageWrite；有权管理者确认目标在某系统无账号，普通员工不可自行声明；unknown 可撤回确认 |
| PUT /v1/assets/metadata | MetadataWrite → RepoFacts / LicenseFacts；明确资源、部门和 expected_version |
| POST /v1/assets/inventories | InventoryRequest(person_id, page_size=1..100)，只接受目标，不接受 Plan/授权范围 |
| GET /v1/assets/inventories/{uuid} | 当前主体本人创建且当前仍有权读取的持久快照 |
| GET /v1/assets/subjects/{person_id}/latest | 当前目标的本人最新快照，无快照为 null |
| POST /v1/inventory/page | 供应方；InventoryPageRequest；必须有服务端只读签名头，个人凭证本身不足 |

AssetResource 包含稳定 id/system/resource_type/version/observed_at/source、保护原因、未知原因和前状态 facts。SystemInventory 包含状态、完整性、页数、版本、时间、游标、结构化 error(code,retryable,source)。InventoryPage 包含 scope_digest、offset、total、next_cursor、complete、mapping_status。HTTP 认证/授权错误沿用 FastAPI detail 契约。

资源 id 使用 `resource_type:外部ID` 避免同系统不同集合 ID 碰撞；`facts.external_id` 保留原供应方 ID。例如 Code repository:abc 与 membership:abc 是不同资源。P3-B 构造资源版本绑定时保留 system、resource_type、这个稳定 id 和原外部 ID，不按名称重新查找。分页 complete 仅表示已结束当前授权范围分页；聚合 complete 还要求没有未知事实。mapping_status 的 confirmed_none 只来自有权登记的 coverage，不从 HTTP 200 或空列表推断。

## 授权及一致性

独立 `inventory_read_v1` 用途签名（120 秒，不自动续期）绑定完整当前主体摘要、租户、可信目标/部门、组织版本、每系统账号和映射版本、资源范围、财务反馈能力、页大小、issued_at/expires_at。系统范围由目录、注册事实和 OPA 决定。游标用独立 `inventory_cursor_v1` 签名，绑定原 grant、系统、观察版本与位置。普通调用者拿不到签发密钥，也没有自由签发接口。

供应方在每页读取业务资源前重查当前人员状态、当前 OPA 和完整 scope，并核对签名、期限、目标及页大小。查询只投影范围内账号及部门资源。原 preview 的新建账号 Ref 约束不变；该凭证不能用于 preview、执行、补偿，也不要求已有执行批准。

每页使用 PostgreSQL REPEATABLE READ/READ ONLY，跨页比较稳定资源版本/摘要与总量。资源内容或版本变化使旧游标拒绝，财务席位池摘要也绑定同许可全部绑定资源的版本，避免数量相同但绑定已替换被当成同一观察。不同系统之间无全局事务，因此 consistency 固定为 per_system_observations，不能宣称全局一致快照。

目标账号关联到范围外仓库、项目或未知费用归属许可时，供应方仅返回“存在未覆盖资产”的阻塞原因，不返回这些资源 ID、内容或跨部门数据，整体保持不完整。缺少映射时无法安全归属未识别账号，不按姓名补关联；已关联但来源未知、服务/紧急账号仍显示保护及未知原因。

已登记账号集合是显式映射的范围，不证明真实 SaaS 中不存在尚未登记的同人账号。MockCorp 历史未归属账号不会被猜测归入目标；缺映射/未知来源需要维护者核实，真实 SaaS 接入必须提供权威人员关联与完整覆盖证明。这个边界也是全部快照禁止直接用于破坏性执行的原因之一。

每系统最多 100 页、聚合 5000 项、20 秒；单查询最多 1000 资源（溢出拒绝），100 账号、1000 范围资源、单页最多 100 项，SQL statement_timeout=2500ms。检测漏页、重复 ID、循环游标、未完成末页、错误总量、版本变化、超时、无权及错误 schema。保留此前已知页和其他系统结果。请求进程中断会留下 collecting，complete=false；重新发起一次新观察，不将旧收集状态包装成成功。

只有四系统均授权、分页完整且无未知事实时 complete=true；保护项仍明确列出。员工缺财务核验或旧数据缺事实时可以完成只读流程，但快照为 partial。所有快照 `usable_for_destructive_execution=false`，包括完整快照。

## P2 / P3-B 依赖

P2 原有两关口、阶段批准、自动调度和 v1 兼容不修改。后续 P3-B 应复用 `docs/p2-stage-contract.md` 的 ResourceVersionBinding，将本轮 source/system/resource ID/version 和快照摘要绑定本阶段获准步骤；还需要供应方条件提交、实际 MCP 协议、原子工具和收据/对账。不能把本轮只读 token 升级为执行授权。本轮不实现接收人实际接管或离职后的独立执行接管。
