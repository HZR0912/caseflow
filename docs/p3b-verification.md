# P3-B：真实 MCP 与阶段受限资产工具验证

> 2026-10-29 剩余验收复核：本文为历史运行记录。此前“未删除重建”“阶段授权已校验”及 P4 完整准入结论超出当时覆盖：准备时当前版本不是历史实例证据，`validate_stage_call` 是供应方接收预检而非 grant 签发。最新结论以 `p3-remaining-acceptance-2026-10-29.md` 和 ADR-0028 为准；历史数字不计入新一轮通过。

> 2026-10-29 复核状态：本文下列数字是原实现的历史记录。2026-10-28 复核发现三个可复现缺陷，原“完整验收通过/P4 准入”结论已暂停；当前以 [P3 增量修复报告](p3-incremental-fix-verification-2026-10-29.md) 的实际验证和最终结论为准。

日期：2026-10-28。**P3-B 在本地 MockCorp 范围验收通过；P2 与 P3-A 前置回归成立，原路线 P3 可以收口并进入 P4 的共享编排实现阶段。** 本次最终后端全套 **807 passed，2470.88 秒**；前端 **66 passed**，Rego **46/46**，类型/构建及 Ruff 通过。下面保留中途失败、修复和真实验证边界，历史报告与被中断的运行不作为本次通过证明。

## 用户流程与本轮范围

现有工作台的资产盘点页可从本人持久完整快照选择仓库、来源账号、接收账号和成员，核对有限计划并明确确认自动办理。主管批准 foundation 后，worker 通过真实 MCP 完成 Owner 过户；随后停在 access，第二位安全审批人批准后才撤销成员。页面从授权接口读取真实关口、责任人、版本、供应方收据与前后变化，刷新恢复申请 ID；不再要求 execute。

API 还支持工单过户、权限调整、席位解绑/重绑、身份软封禁及四系统受控恢复原语。Money 阶段要求独立财务审批，security 不能代签；第二阶段 Money 和其他系统动作混合明确拒绝。所有流程两个阶段都必须非空。页面本轮仅提供 Owner 过户 + 成员撤权最小表单，其他动作通过严格 API/schema 调用，没有声称完整离职/转岗/到期或 P4 回收引擎已实现。

## 实现、迁移与契约

| 文件/契约 | 实际增量 |
|---|---|
| pyproject.toml、uv.lock | 固定官方 mcp==1.28.0，Python 3.12；未另建领域服务 |
| core/tools/mcp_gateway.py、apps/mockcorp/mcp_server.py | SDK ClientSession/Server/stdio；独立进程 initialize/list_tools/call_tool，输入/输出 schema 校验及结构化结果一致性 |
| core/assets/operations.py、apps/mockcorp/preview.py、core/graph/contracts.py | 新增 11 个资产动作的单一 schema 白名单，22 个 MCP 工具发现，严格字段与版本输入 |
| core/assets/workflow.py、core/graph/stages.py、core/jobs/service.py | 服务端从完整快照冻结计划、资源及接收账号版本，复用 P2 两关/任务/事件/grant；新资产模式强制 MCP |
| core/tools/stage_provider.py、policies/authz.rego | 供应方从持久批准事实重验步骤、计划、关口、资源/参数、cf7 键、期限、当前身份与 OPA；旧整单 grant 不能调用新工具 |
| apps/mockcorp/asset_operations.py、asset_invariants.py、store.py | 登记锁→租户状态锁；条件检查、业务变化、证据、正式收据/oplog 同事务；历史 HTTP/补偿也遵守 Owner 不变量 |
| core/tools/gateway.py、saga.py、provider_auth.py、core/policy/opa_client.py | 共享补偿签名构造；旧 Saga 来源上下文与新资产动作隔离，保留已批准旧流程的席位补偿，HTTP/MCP 复用同一验证和域服务 |
| migrations/versions/0015_asset_operation_evidence.py | 新增 mockcorp_asset_effects；两个人员映射 FK 延迟至事务提交检查，支持原组织替换 API 停用已映射人员；0014 及更早迁移不改 |
| apps/mockcorp/sessions.py | 仅验证明确映射的 MockCorp 登记会话；软封禁后身份/邮箱 inactive、支持的会话 revoked；恢复不复活旧会话 |
| apps/api/assets.py | POST operations/preview、POST operations、GET operations/{request_id}/effects；每次读取重新校验当前范围和财务能力 |
| apps/web/src/AssetOperationPanel.vue、AssetInventoryPanel.vue | 原页增量表单、确认、轮询、已提交效果/版本/收据、刷新与撤权清除 |
| tests/test_mcp_asset_integration.py、test_mcp_asset_versions_integration.py、mcp_worker_process.py、tests/policies/asset_stage_test.rego | 真协议/业务/故障/条件更新/旧 Saga 兼容联动；不以纯策略替身代替 |
| docs/p3b-mcp-contract.md、ADR 0025、README/.env.example、scripts/p3b_demo.py | 运行/授权/工具/兼容契约、配置和可重复隔离演示 |

关键状态沿用 P2：提交→foundation 挂起→已批准且持久任务→第一阶段执行→access 挂起→独立批准→第二阶段执行→succeeded；拒绝、取消、过期、版本或资格冲突会保留已发生效果并停止后续。未知提交先读原收据，禁止新键重放和自动恢复身份。

## 实际命令与结果

数据库命令均通过 scripts.verify_integration 创建新的 caseflow_verify_*，在本库 head→base→head 后测试，finally 只删除自己创建的库。未删除原有验证库，未迁移/降级演示库。

| 命令 | 本轮实测 |
|---|---|
| uv run python -m scripts.verify_integration -v --tb=short | **807 passed，2470.88 秒（41 分 10 秒）**；包含 P0/P1 审计原子性、P2、P3-A、预演授权及新增 39 项 MCP 联动，无跳过项；退出码 0，库已删除，tmp/p3b-final-recheck.log |
| uv run python -m scripts.verify_integration tests/test_background_integration.py tests/test_stage_workflow_integration.py::test_real_arq_rebuilds_lost_wakeup_and_advances_both_stages -v --tb=short | **21 passed，28.40 秒**；真实 Redis/ARQ、PostgreSQL 调度与原两关资源/收据断言通过；库已删除，tmp/p3b-arq-global-recheck.log |
| uv run python -m scripts.verify_integration tests/test_mcp_asset_versions_integration.py -k 'receiver or legacy or restore' -x -v --tb=short | **7 passed、8 deselected，296.88 秒**；四系统恢复 ABA、接收版本变化、旧 HTTP/MCP Saga 来源补偿；库已删除，tmp/p3b-version-contract-final.log |
| npm test -- --reporter=dot（apps/web） | **66 passed、12 个文件**；含切换身份后忽略在途预演/提交响应，apps/web/tmp/p3b-tests-final.log |
| npm run build（apps/web） | vue-tsc 类型检查与 Vite 生产构建通过；apps/web/tmp/p3b-build-final.log |
| node scripts/check-asset-operations.mjs（apps/web） | 实际 Edge/Playwright 页面表单→确认→两关/收据→刷新→移动端→撤权清除通过；**API 响应模拟**，不作为真实授权证明；apps/web/tmp/p3b-browser-final.log |
| opa test policies tests/policies -v、opa fmt --diff --fail policies tests/policies（本机 OPA 1.4.2） | **46/46**，格式通过；tmp/p3b-opa-final.log、p3b-opa-format-final.log |
| uv run ruff check .、uv run ruff format --check . | 修正 ARQ 测试后再次通过；tmp/p3b-lint-final.log、p3b-format-final.log |
| uv run python -m scripts.p3b_demo | **2 passed，61.08 秒**；真实 MCP 两关资源/收据与提交后断开响应查原收据；库已删除，tmp/p3b-demo-final.log |
| uv run python -m scripts.inventory_db_probe tmp/p3b-database-after.json；Python 比较前后 JSON | **前后清单严格相等**：原有 10 个验证库全部保留，本轮无新增库遗留，演示库仍为 0011_audit_events；tmp/p3b-database-cleanup.json |
| PowerShell Get-CimInstance Win32_Process（只读核对 PID/创建时间和测试模块） | 本轮记录的进程已退出；无活动 MCP/worker/pytest 验证进程或测试 Vite 5189；tmp/p3b-process-cleanup.json |

中间复现与失败保留：SDK 配置中 SecretStr 掩码导致签名错误、creation_key 长度、旧自动意图模式白名单、预演字典返回、恢复测试误选收据/有既有席位接收人等已修复。补充版本测试先出现 5 failed/8 passed（tmp/p3b-versions.log）：接收账号字典重复键、恢复夹具提前选择已过户工单，以及将网关安全错误码当成供应方精确码；修正夹具并直接核对供应方 oplog 精确错误和零收据，未放宽状态/收据断言。后续中间运行仍加载旧测试模块的失败也保留，不算最终成功。

真实 Rego 复现发现 money.unbind_seat 与历史 Saga 权限同名，新增兼容规则测试先 **45/46**（tmp/p3b-legacy-seat-repro.log）。修复只接受经服务端核对的原成功 bind 来源，旧 grant 直调新资产工具仍拒绝。补充真实 HTTP/MCP Saga 回归覆盖解绑、增量退款与撤回成员，不用策略假对象遮掩。全套因新增接收版本契约和此兼容修复曾主动终止，均不记为通过；对应 wrapper 已输出删除验证库。

首轮完成的全套结果为 **806 passed、1 failed，2562.80 秒**（tmp/p3b-accepted.log），隔离库已删除。失败位于原 P2 真实 ARQ 测试的首个 `dispatch_due == 1`：完整套件共享验证数据库，另有合法待恢复任务，全局扫描实际返回 2。修正仅限测试对全局队列的假设：精确核对所有 due ID 都已入队，本申请仍要求恰好一条唤醒；仅删除本申请的唤醒再验证重建，并保留原先两关状态、资源数量和四张正式收据断言。未改调度器、审批或执行逻辑，也未清除其他申请来制造单条结果。21 项后台/ARQ 联动通过后，重新运行的完整 807 项全部通过，原失败用例也在该完整运行中通过。

git diff --check 仍报告既有 apps/api/approvals.py 的 CRLF/行尾空白（tmp/p3b-diff-check.log），本轮未为此重排用户原有成果；该项不记为通过。Python 静态/格式检查的实际结果以上表 Ruff 为准。浏览器首轮标签选择器未匹配，修正后重跑通过，并实际检查桌面/移动截图；未隐藏该失败或声称模拟 API 是真实后端。

## 逐项业务验收及证据边界

下面业务断言已在本次最终全套中通过；浏览器模拟 API、故障注入和未接真实 SaaS 的边界单独列明，避免用测试总数替代授权闭环。

| 要求 | 测试/核对事实 |
|---|---|
| 协议发现与读操作 | 官方 SDK 跨独立 Python 进程发现 schema、四系统受限查询、原合法预演、execution.receipt；服务端身份来自连接凭证，未将 tenant/批准权限加进工具参数 |
| 双关口实际写入 | 主管批准后数据库 Owner=接收账号、原成员仍在，只有一张过户收据；第二关独立批准后成员删除，两张持久收据；越过第二关调用拒绝 |
| 全部新增写动作 | 7 个正向动作与 4 个恢复原语；dry_run 不改业务/正式收据，同键重放不新增，相同键变参（包括重新签名但不在冻结计划中）拒绝 |
| 每动作版本冲突 | 7 个正向动作逐项注入外部供应方修改，dry_run/正式写均拒绝且不覆盖；4 个恢复逐项做内容恢复但版本递增的 ABA，仍拒绝恢复、零恢复证据 |
| 可信接收人 | 明确映射、当前有效、同部门、人员类/非保护、有接收资格；Owner 还要求已有成员；确认后接收账号版本变化拒绝 |
| 身份/范围/授权 | 无签名、伪租户/申请/计划/关口/步骤/参数、过期、旧整单 grant、目录停用、当前撤权、OPA 不可达均拒绝；读取旧快照/effects/events 也重新校验 |
| Owner 与保护 | 两个已独立批准的请求并发移除唯一 Owner，实际成员和 Owner 保留、零撤权收据；服务/紧急账号保护由供应方重查；历史补偿/HTTP 不得绕过 |
| 盘点完整性 | P3-A 原漏页/循环/单系统失败回归；资产申请要求四系统完整，供应方再次验证持久快照完整性；被破坏的证据零写入 |
| 资金与容量 | unbind/rebind 只改用户绑定与可用池事实，余额、订阅和退款不受影响；资金动作需 finance，恢复容量不足拒绝；旧真实补偿退款按确认效果追加 |
| 软封禁与恢复 | 封禁后登记会话访问 403；独立批准恢复可恢复本次 active 字段，原会话仍 revoked。没有真实企业认证/SSO 接入 |
| 响应丢失与重启 | MCP 服务端业务提交后 os._exit(73)，客户收到未知结果后读原 cf7 收据；独立 worker 提交后被 kill，再用另一独立 worker 扫描恢复；grant 密文/签发/期限不变、步骤 attempts=1、无第二阶段偷跑 |
| 业务页面 | 真实浏览器渲染和交互，有限表单/显式确认、真实接口结构的关口/版本/效果展示、刷新、撤权清除；成功与撤权响应为浏览器测试合成 |

故障注入只用于失败边界：分页响应/超时由测试 transport 注入；版本测试通过隔离供应方的既有事务 store 模拟外部内容改变/ABA，有自己的 external.edit 收据，不将这些准备动作伪称为通过业务 API 授权的资产成功。批准和成功资产动作仍经过实际 API、真实 OPA、阶段服务、真实 MCP 与持久供应方。失效/完整性证据故障有意修改隔离表，不用于制造通过。

## 兼容、运行边界与下一阶段

既有用户脏工作区完整保留；本报告只描述本轮增量，不把整体 git diff 数量当成本轮工作量。未改旧迁移、历史计划摘要、批准快照、正式收据和审计链。v1 保留显式 execute，不因升级自动开工；v2 新资产模式不复用旧整单授权。新增迁移需由正常发布流程应用，本轮没有升级演示库。

真实部分：本地 PostgreSQL、Alembic、OPA 1.4.2 HTTP 服务、真实 MCP SDK/stdio/独立供应方进程、FastAPI 实际路由、MockCorp 持久领域/收据/资源版本、Python 进程强杀与重新扫描。API 多数用 httpx ASGITransport；原 P3-A 回归还有 loopback TCP/重启，不能将本轮 ASGI 描述成整套独立网络部署。MockCorp 为合成供应方，人员、部门和资源为隔离测试数据，没有真实 SaaS、真实企业 SSO、付费供应商或模型调用。没有远端 GitHub Actions 运行证据。

MCP 每次调用独立进程的代价是延迟，不是高吞吐远程连接方案。未实现远程 OAuth/身份联邦、连接池、完整离职接管、联合安全/财务第三关、自动计划重算/续签、P4 Undo of Revoke 编排、采购/预算或订阅取消。恢复原语作为新的双关口申请的一步，尚无独立单阶段恢复产品；明确拒绝无法恢复的外部修改或容量条件，不自动重新启用身份。

Money 动作除第二关财务批准外，还要求原盘点主体保有 `finance.preview_balance` 与完整四系统快照；普通员工不会因财务签字而获得资金/容量读取范围。职责仅覆盖单系统的专员无法取得本模式要求的完整快照时保持阻塞；跨主体合并盘点和联合签字未实现。本轮资金成功场景使用明确持有相应多角色/能力的申请人和独立财务签字人，没有将所有测试主体改为 admin。

P3-B、原 P3 与 P4 准入结论：**P3-B 本轮限定范围通过；P2/P3-A 前置回归通过，原 P3 在合成 MockCorp、真实 PostgreSQL/OPA/MCP 的范围完成。具备进入 P4 共享交接回收引擎开发的条件。** P4 仍须实现资产逐项去向、跨资源依赖 DAG、封禁前重盘点、生命周期隔离、场景失败策略与差异恢复编排；这些不能因工具已存在就标为完成。本轮没有实现 P4–P7、部署或真实 SaaS 写入。

重复运行：

```powershell
cd 'D:\AI item\caseflow'
uv sync --frozen --extra dev
uv run python -m scripts.p3b_demo
uv run python -m scripts.verify_integration -v --tb=short
cd apps/web
npm test -- --reporter=dot
npm run build
node scripts/check-asset-operations.mjs
```

更详细的工具、启动配置、授权与恢复条件见 p3b-mcp-contract.md 和 ADR 0025。演示创建并清理自己的 caseflow_verify_*；需要真实 PostgreSQL、OPA 1.4.2 和建/删验证库权限。MCP 工具可通过 `uv run python -m apps.mockcorp.mcp_server` 由可信 SDK 宿主启动；凭证只传可信子进程环境，不能写进浏览器/模型参数或复制到文档。
