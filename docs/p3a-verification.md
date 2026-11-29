# P3-A 资产模型与四系统受限盘点验证

日期：2026-10-28。**P3-A 本地验收通过；P2 在本轮最终全套回归继续通过。** 完整 P3 尚未完成，P3-B 未实现。以下均为本轮实际运行证据，不以历史 P2 数字代替。

上句记录 P3-A 交付时点；后续 MCP 和阶段受限写入已在 [P3-B 验证报告](p3b-verification.md) 验收，本报告的历史证据与只读边界保持不变。

## 解决的问题与可用流程

原项目只有执行后资源和整租户调试 state，缺少可信人员与外部账号映射、资产职责事实以及可复用的受限盘点。现在可由有权维护者显式登记账号/保护、人员映射、Code Owner 和 Money 许可事实；用户在现有工作台“资产盘点”选择可见人员并只读观察四系统，查看各系统分页进度、保护项、未知和失败原因。刷新恢复本人持久快照；目录停用或权限/映射变化后旧读取拒绝。

完整观察也不产生执行授权。非财务主体只看合法绑定及非费用状态，资金和容量核验明确受限；缺事实保持 partial，不能用成功/失败探测整租户余额。无原始全租户 state、任意 Plan 或客户端自报授权范围入口。

## 本轮修改

| 文件 | 增量 |
|---|---|
| migrations/versions/0014_asset_inventory.py | 显式账号、映射、无账号确认、扩展事实、资源修订/墓碑、持久快照；旧资源不补造映射/Owner/订阅 |
| core/assets/contracts.py | HTTP/未来 MCP 共用严格输入输出、版本、分页、失败和完整性 schema |
| core/assets/scope.py、auth.py | 当前目录/OPA 范围、独立 inventory_read_v1 授权及游标签名 |
| core/assets/registry.py | 范围和能力控制的账号/保护/映射/事实管理，乐观版本及事务审计 |
| core/assets/service.py | 四系统并发、串行有界分页、异常/资源变化检测、逐系统持久进度和重新授权读取 |
| apps/mockcorp/inventory.py、main.py | 持久供应方独立重验授权，SQL 范围投影与只读重复读页，不调用 snapshot/transact |
| apps/api/assets.py、main.py | 目标选择、管理和只读快照 API，原 lifespan/身份依赖复用 |
| core/policy/opa_client.py、policies/authz.rego | 独立 inventory_system 可信上下文，系统职责和管理能力规则 |
| apps/web/src/AssetInventoryPanel.vue、App.vue | 原侧栏和工作台增量盘点页面、刷新、轮询、撤权清除 |
| tests/test_asset_inventory_integration.py、test_asset_contracts.py、tests/policies/inventory_test.rego | 真实联动、分页故障、历史迁移、协议和严格事实 schema |
| apps/web/tests/assets.test.ts、scripts/check-assets.mjs | 组件及浏览器展示/刷新/撤权检查 |
| scripts/p3a_demo.py、inventory_db_probe.py | 隔离演示和只读数据库前后清单核对 |
| docs/p3a-contract.md、ADR-0024、ADR 索引 | 状态/授权/工具契约、兼容边界与阶段依赖 |

工作区原有大量未提交/未跟踪 P0/P1/P2、UI、CI 成果保留。上表仅列本轮涉及的增量，不能用整个 git diff 数量代表本轮。没有修改已应用的 0011/0012/0013 迁移、preview_auth 或执行器，也没有新增回收/破坏性工具。

## 实际运行

本地日志在忽略目录 tmp/ 与 apps/web/tmp/，没有写入访问码或数据库密码。数据库测试均通过 scripts.verify_integration 新建随机 caseflow_verify_*，迁移 head→base→head 并在 finally 删除自己创建的库；有旧数据的 0013→0014 测试也仅在该验证库执行。

| 命令 | 实测结果 |
|---|---|
| uv run python -m scripts.verify_integration -v --tb=short | **768 passed，1259.55 秒**；退出 0，无 skip；包含原 741 项及 P3-A 25 项联动/迁移、2 项 schema；临时库已删除，tmp/p3a-accepted.log |
| uv run python -m scripts.verify_integration -q --tb=short | 中间版本 760 passed，1215.70 秒；包括原 741 项回归和当时 19 项盘点；验证库已删除，tmp/p3a-full-backend.log |
| uv run python -m scripts.p3a_demo | **25 passed，278.84 秒**；最终契约，含确认无账号、跨部门来源管理、真实网络及重启、ASGI、分页异常和迁移；验证库已删除，tmp/p3a-demo-accepted.log |
| uv run python -m scripts.verify_integration tests/test_asset_inventory_integration.py -k 'loopback or forged' -q --tb=short | 2 passed，21 deselected，34.51 秒；真实 loopback HTTP + 强杀 API 重启，tmp/p3a-http2.log |
| uv run python -m scripts.verify_integration tests/test_asset_inventory_integration.py -k 'four_system or unknown_source or reclassify or unknown_account' -q --tb=short | 4 passed，20 deselected，35.78 秒；最终接收资格/跨部门来源约束，tmp/p3a-final-boundaries.log |
| uv run python -m scripts.verify_integration tests/test_asset_inventory_integration.py -k 'absence or four_system or loopback' -q --tb=short | 3 passed，22 deselected，53.27 秒；授权“确认无账号”、四系统资源及真实 HTTP/重启；tmp/p3a-absence.log |
| uv run python -m pytest tests/test_asset_contracts.py -q | 2 passed；重复 Owner 不构成共同 Owner、未知费用不能声明完整 |
| npm test -- --reporter=dot（apps/web） | **62 passed，11 个文件**；apps/web/tmp/p3a-frontend-final.log |
| npm run build（apps/web） | vue-tsc 与 Vite 生产构建通过；apps/web/tmp/p3a-build-final.log |
| node scripts/check-assets.mjs（apps/web，已有 Vite 5187） | 浏览器通过；目标选择、只读盘点、持久结果刷新、保护/未知、移动端、撤权清除；apps/web/tmp/p3a-browser.log |
| opa test policies tests/policies（真实 OPA 1.4.2） | 41/41 passed；tmp/p3a-opa-final.log |
| opa fmt --diff --fail policies tests/policies | 通过；tmp/p3a-opa-format-final.log |
| uv run ruff check .、uv run ruff format --check . | 通过，254 个 Python 文件符合格式；tmp/p3a-lint-final.log、tmp/p3a-format-final.log |
| uv run python -m scripts.inventory_db_probe tmp/p3a-database-after.json，再用 Python 断言 before==after | **通过**；前后清单完全一致，原有 10 个 caseflow_verify_* 库均保留，演示库仍 0011_audit_events，本轮所有新库已清理；tmp/p3a-database-before.json、p3a-database-after.json、p3a-database-cleanup.json |

中途失败未隐藏：最初夹具向原 money.bind_seat 多传 item，以及持久 fixture 未传事务键，均修正夹具后原断言通过；真实 HTTP 首次用普通 uvicorn 导致 Windows Proactor 与 psycopg 不兼容，返回 500（tmp/p3a-http.log）。改用项目已有 scripts.serve_api 的 Selector 启动方式后同用例通过，没有改变业务授权或降低断言。未增加 skip/continue-on-error，未把所有主体改为 admin。

另外运行 git diff --check，整个既有脏工作区仍报告未在本轮修改的 apps/api/approvals.py 等文件的 CRLF/尾部空白；日志 tmp/p3a-diff-check.log。没有为消除此提示重排或重写用户既有成果；该项不记为通过。本轮 Python 格式验收依据实际 Ruff 检查。

## 可重复成功和失败证据

- 成功：每人 3 个外部账号/系统，四系统页大小 2；逐项集合核对 Identity 6、Code 7、Ticket 7、Money 9 个资源 ID。唯一 Owner 为 code-1，而 admin 成员为 code-0，证明 Owner 不由权限推断。另验证共同 Owner、2 个未结/1 个已结工单、3 个已占用许可及各自 2 个可用池席位、active 订阅和续费。
- 直接读取缺 grant 403；合法同 grant/参数重复页可读，资源状态和正式收据不变；改人员、页大小、主体、租户、系统、scope 签名或过期均拒绝。目录停用、角色/能力撤销、映射更改后原 token 或旧快照不可重放。
- 同部门员工不能看同事；主管跨部门拒绝；快照仅创建人当前授权可读；HR 无 Money/Code/Ticket，security 无 Money；无财务反馈能力时不含总账、价格/费用或 available_pool。映射管理还要求显式 assets.manage；技术 admin 无该能力同样拒绝。
- 缺映射、冲突、未知来源账号、服务/紧急账号、未知会话与接收资格、未确认订阅/未来费用均明确保留为未知/保护。只有有权管理者显式确认无账号才返回 confirmed_none 和空完整结果，员工自行声明拒绝，已有映射时拒绝矛盾确认，撤回确认后旧快照拒绝。已注册在外部门的 Identity 不能被本部门管理员登记为本部门账号。
- 范围外工单/未知费用归属许可不返回 ID 或内容，保留“未覆盖资产”原因；不将范围内局部列表包装成该人的完整资产。
- 单系统超时/403、漏页、循环游标、截断末页、错误 schema、跨页版本变化均使整体 partial，并保留其他系统及已知页。真实 code.set_permission 改变资源版本后旧游标 409；OPA 实际不可达时四系统拒绝。原授权回归覆盖 OPA 未定义/错误响应。
- 真实持久 MockCorp、真实 API/供应方两个网络进程，经 HTTP 完成四系统多页；强杀 API 后重新启动，读取同一持久快照且结果一致；业务状态和正式收据前后严格相等。
- 在有历史用户及正式收据的 0013 验证库迁移 0014，验证原 JSON/收据相同、新账号/映射/扩展事实为空、原资源修订起点为 1。未把历史数据静默映射为某个人。

## 真实与替身

真实：本机 PostgreSQL、Alembic 迁移与隔离清理、OPA 1.4.2 HTTP 服务、实际 FastAPI 路由、SQL 范围投影、持久 MockCorp 域/收据、真实 loopback HTTP 和独立 API/供应方进程、API 强杀重启。后端全套还实际复验原 P2 checkpoint、Redis/arq 和进程故障场景。

合成：MockCorp 本身是虚构供应方，不是真实 SaaS。资源通过现有 MockCorp 域执行生成，账号/Owner/订阅扩展通过有权管理 API 登记；已结历史工单用隔离测试 store 的域事务准备，未冒充真实 API 写成功。分页异常和单系统超时由测试 HTTP transport 修改响应/注入异常，只用于失败路径，不能作为真实供应方成功证明。

浏览器：Edge/Playwright 实际渲染和交互，但 API 为模拟响应，独立于真实后端授权验收；截图 apps/web/tmp/assets/inventory-desktop.png、inventory-mobile.png。没有真实 SaaS、MCP 或付费供应商调用，没有远端 CI 运行证据。

## 兼容、限制与下一阶段

无全局一致快照，各系统仅标记自己的观察时间和版本；盘点期间变化必须重盘。已读取的事实是历史观察，不表示随后资源不会变化。请求进程中断的 collecting 快照仍不完整，页面可恢复读取，重新盘点生成新快照；不在本轮引入后台回收任务。

会话、接收资格、Owner 和订阅是 MockCorp 的显式事实，不代表真实 SaaS 查询确认。未知源账号不能通过姓名归属。数据量超预算时明确拒绝/部分结果，目标选择超过 200 时 complete=false，尚无大组织的目标搜索界面。页面只有只读盘点，映射/事实管理通过受限 API；不存在破坏性写 UI。

演示库实测仍为 0011_audit_events；本轮不替用户升级演示库。运行界面需按正常部署流程将目标库迁移到 0014、加载本轮 OPA 并配置显式资产管理/财务能力、真实目录和注册事实。**P2 与 P3-A 均通过本轮回归，允许开始 P3-B 的受限集成工作；完整 P3 尚未完成。** P3-B 下一步仅可复用 P2 阶段 grant 和本轮 schema/版本事实，实现真实 MCP 适配、原子受限工具和条件提交；不可复用 inventory_read_v1 做破坏性执行。本轮不实施 P4 或离职接管。测试所启动的 API/供应方/OPA 进程及本轮 Vite 均已停止。

重复运行：

```powershell
uv run python -m scripts.p3a_demo
uv run python -m scripts.verify_integration -v --tb=short
cd apps/web
npm test -- --reporter=dot
npm run build
# 已启动本地 Vite 后，仅检查页面：
node scripts/check-assets.mjs
```
