# P8 收尾实现与验证（2026-11-02）

本报告追加记录，不替换早期报告、失败日志或 P7 准入结论。**当前尚不能宣布 P8 完成，不能以此进入 P9。** 下方按本轮实际命令记录，运行中的批次不计通过；最终补充位于文末。

## 解决的问题与实现范围

1. 工作台能力使用后端 `WorkspaceCapabilities`、生成的 JSON Schema/TS 类型和真实响应契约测试；资产入口读取 `readable_inventory_systems`，保持逐系统授权。人员详情另给出目标范围内的动作可用性、理由、四系统盘点状态、快照与接收确认版本；接收人不获得完整盘点、补正说明、审计或审批投影。
2. 身份/能力刷新、对象撤权、采购轮询、Memory/Trace/审计/对账读取增加清理及代次保护。事件轮询每个申请/身份一条循环、游标单调、ID去重排序、断网退避；鉴权拒绝停止受限资源续读。采购原键恢复只保存最小业务标识，不持久保存人员/用途/报价载荷，不换键重买。
3. 统一关口、责任人、批准范围、金额、真实DAG。高额采购主管确认仍无付款效果；退款取原退款金额/收据，不求空报价的零金额。人员保留局部接收/回收事实，并接入有权限的共享审批投影。
4. 服务端自然语言入职/离职/转岗/采购分流进入原强类型模型，描述须显式核对；采购仍需可信报价。切业务清旧字段和预览。422字段可关联输入、定位、恢复原辅助说明。
5. 新增持久退回补正：原因、需补字段、原计划/版本、唯一后继、重新确认/审批。拒绝和补正不再混用。原授权停止、关联和审计事务提交，不拷贝签字。四业务无已有效果的补正已有真实页面证据。
6. 新页面取消使用有原因、原计划摘要及稳定操作UUID的接口，保留旧无body取消接口兼容。人工结案保留原失败journal，须真实供应方核对，不宣称退款或交付成功。
7. 扩大回归发现供应方对账把P7 `ledger.entry`误当带`id`的资源差异。修复为原收据键读取追加分录，逐字段验证；分录缺失/不匹配为未确认。不会改历史收据、账务或余额。
8. 退款补正增量接入原付款退款操作事务，绑定原订单/父申请/申请人/补正ID；重新两级审批及原键恢复。页面最终验收另记，不能以后端单测替代。

## 文件与契约

主要后端：`apps/api/workspace.py`、`approvals.py`、`personnel.py`、`procurement.py`、`main.py`；`core/graph/corrections.py`、`approval_service.py`、`stages.py`；`core/access_lifecycle/presentation.py`、`intake_preview.py`、`personnel.py`；`core/procurement/narrative_intake.py`、`operations.py`；`apps/mockcorp/reconciliation.py`、`store.py`。

主要页面：`App.vue`、`session.ts`、`workspace-capabilities.ts/json`、`workflow.ts`、`StageTimeline.vue`、`RequestDetail.vue`、`PersonnelPanel.vue`、`ProcurementWorkspace.vue`、`ConversationPanel.vue`、`RequestForm.vue`、`CorrectionPanel.vue`、`FieldErrors.vue`、`MemoryPanel.vue`、`ReconciliationPanel.vue`、`TraceApp.vue`。

新迁移仅 `0031_workspace_corrections.py`，不修改0027/0028及其他历史迁移。原审批、计划、input_hash、收据、账务和制度不回写。ADR0040先于对应契约实现记录，ADR0039保留历史并追加更正。

接口增量：

- `GET /v1/workspace/capabilities`：发布真实响应schema，入口能力不替代对象授权。
- `POST /v1/approval-requests/{id}/return-for-correction` 和人员对应入口：操作键、原版本、当前关口、原因、字段；独立审核人及目标范围检查。
- 原创建接口的 `Correction-Id`：相同业务、申请人、唯一后继；内部`p8c:`与普通/P7操作键空间隔离。新版本签字为空。
- `POST /v1/approval-requests/{id}/cancellation`：`operation_id/plan_hash/reason`。同键改载荷拒绝，旧`/cancel`兼容不扩大权限。
- `GET /v1/procurement/attempts/{key}`：当前身份按原键只读恢复，支持补正关联校验。
- 人员预览/确认、对象`actions`、`inventory_summary`和授权`approval_view`。
- 原退款入口支持`Correction-Id`，原付款锁下原子记录补正关联和退款操作，不能改父申请或订单。

整个工作区本来有大量未提交/未跟踪文件，`git diff --stat`不是本次独立变更清单。未执行reset/clean、未提交、未生产上线。

## 原十个失败点的前后证据

原样重现：`tmp/p8-workspace-initial-repro-20261102.log`，**10失败、1通过**。原独立报告和`p8-independent-probes-v4-20261102.log/xml`保留。

修复后独立docs探针：`tmp/p8-closeout-probes-fourth-20261102.log/xml`，**11通过**，包括真实能力字段入口、身份能力刷新、撤权详情清理、同ID单循环、乱序游标、采购财务关口、confirmation-only、退款金额、自然语言转岗、业务切换清理及正常退出对照。组件测试使用显式API替身，不证明服务端资金效果。

## 已完成批次（不是历史结果）

| 命令批次 | 原始日志/XML前缀（tmp/） | 结果 |
|---|---|---|
| P8/P0/P1/P2/P5/P7主回归 | p8-closeout-regression-second-20261102 | 203 passed，1689.05s，库已清理 |
| P8补正/能力及P6人员 | p8-closeout-contracts-third-20261102 | 26 passed，421.68s，库已清理 |
| 全前端组件 | p8-closeout-web-sixth-20261102.log | 19文件94 passed（随后新增字段测试另记） |
| vue-tsc | p8-closeout-types-sixth-20261102.log | 通过 |
| 构建 | p8-closeout-build-fourth-20261102.log | 通过；不代表后续源码已构建 |
| OPA | p8-closeout-opa-fifth-20261102.log | 73/73 passed |
| 账务对账修复+Saga | p8-ledger-reconciliation-repair-20261102 | 33 passed，35.48s |
| 真实撤权页面+账务反例 | p8-live-revocation-ledger-20261102 | 13 passed，31.29s |
| 接收人裁剪+后端schema | p8-projection-scope-20261102 | 12 passed，53.07s |
| 四业务补正页面+退款恢复 | p8-closeout-browser-fourth-20261102 | 4 passed、1 failed，216.33s；不算整批通过 |

### 精确命令

根目录PowerShell（每个数据库命令均通过唯一随机`caseflow_verify_*`执行head→base→head，清理自身库）：

```powershell
$env:PATH="$env:LOCALAPPDATA\Programs\opa;$env:PATH"
uv run python -m scripts.verify_integration tests/test_p8_corrections_integration.py tests/test_p8_workspace_policy.py tests/test_p8_workspace_integration.py tests/test_p0_p1_http_closure.py tests/test_stage_workflow_integration.py tests/test_p5_onboarding_integration.py tests/test_p5_onboarding_rollback_integration.py tests/test_p7_procurement_integration.py tests/test_p7_completion_integration.py tests/test_p7_repair_integration.py tests/test_p7_edges_integration.py tests/test_p7_recovery_integration.py tests/test_p7_operations_integration.py tests/test_p7_initial_replay_integration.py tests/test_p7_policy.py -q --tb=short --junitxml=tmp/p8-closeout-regression-second-20261102.xml *> tmp/p8-closeout-regression-second-20261102.log
uv run python -m scripts.verify_integration tests/test_p8_corrections_integration.py tests/test_p8_workspace_integration.py tests/test_p6_personnel_integration.py -v --tb=short --junitxml=tmp/p8-closeout-contracts-third-20261102.xml *> tmp/p8-closeout-contracts-third-20261102.log
uv run python -m scripts.verify_integration tests/test_reconciliation.py tests/test_reconciliation_integration.py tests/test_saga_integration.py -v --tb=short --junitxml=tmp/p8-ledger-reconciliation-repair-20261102.xml *> tmp/p8-ledger-reconciliation-repair-20261102.log
uv run python -m scripts.verify_integration tests/p8_browser_acceptance.py::test_real_page_directory_revocation_clears_visible_session tests/test_reconciliation.py -v --tb=short --junitxml=tmp/p8-live-revocation-ledger-20261102.xml *> tmp/p8-live-revocation-ledger-20261102.log
uv run python -m scripts.verify_integration tests/test_p6_personnel_integration.py::test_receiver_specialist_role_does_not_expand_department_read_scope tests/test_p8_workspace_integration.py -v --tb=short --junitxml=tmp/p8-projection-scope-20261102.xml *> tmp/p8-projection-scope-20261102.log
& "$env:LOCALAPPDATA\Programs\opa\opa.exe" test policies tests/policies *> tmp/p8-closeout-opa-fifth-20261102.log
```

apps/web目录：

```powershell
npm test -- --run *> ../../tmp/p8-closeout-web-sixth-20261102.log
npx vue-tsc --noEmit *> ../../tmp/p8-closeout-types-sixth-20261102.log
npm run build *> ../../tmp/p8-closeout-build-fourth-20261102.log
npx vitest run --config ../../docs/review_probes/p8_vitest_20261102.config.ts --reporter=default --reporter=junit --outputFile.junit=../../tmp/p8-closeout-probes-fourth-20261102.xml *> ../../tmp/p8-closeout-probes-fourth-20261102.log
```

以上为已执行命令，重跑应改日志名。未用`-x`、skip/xfail或降低业务断言制造通过。

## 真实页面与替身边界

真实Edge加载生产构建，实际HTTP API、PostgreSQL、OPA、Redis worker和MockCorp。
P5/P6/P7写入通过配置的MCP stdio；供应方报价/对账为HTTP。各运行目录的
`api.log/worker.log/supplier.log`、逐页`browser.json/page.png`及`verification.json`
保存对应请求、关口、收据和资金事实。HTTP/ASGI不算MCP证据，身份、组织和
初始资源为合成测试数据，无真实付费供应商。故障注入单列，不替换业务响应。

四业务补正已通过目录：`tmp/p5-browser/p7-e0a74b3b38`（员工/主管，移动采购）、
`p8-onboarding-correction-2d9000d3c3`、`p8-offboarding-correction-07aaf13929`、
`p8-role_change-correction-9bc363be4b`（员工/HR）。
真实停用撤权：`p8-live-revocation-9c3cb30b60`，通过目录管理API停用后已打开页面
自动清空；供应方效果不变。正在重跑的最终五角色流程结果另记。

## 保留的失败与实现事故

- `p8-corrections-first-20261102`：1失败9通过，内部补正创建键超varchar36；修复为保留`p8c:`的UUID摘要键。
- `p8-real-browser-first-20261102`：2通过2失败，原页面理由/接收人表单定位过宽，修复定位保留业务断言。
- `p8-closeout-browser-third-20261102`：12通过1失败，退款恢复读取到running；脚本匹配了时间线里的“已完成”而非申请终态。现等待明确当前申请状态，仍验证唯一退款/流水。
- `p8-closeout-browser-fourth-20261102`：4通过1失败，财务关口推进尚未完成时列表等待仅5秒；改等真实持久状态，不修改响应。
- `p8-closeout-web-third-20261102`：89通过1失败，Trace错误响应替身没有真实Response.json；改为真实Response形状且继续断言不泄漏错误体。
- `p8-reconciliation-diagnostic-20261102`：账务diff无id导致对账503，保留原错误，修复后33项通过。
- 执行中曾误用Add File覆盖未跟踪的`core/procurement/intake.py`；已当时告知用户，从同线程完整原始读记录+后续唯一patch恢复，新增路由迁至`narrative_intake.py`。证据`tmp/p8-intake-restore-20261102.json`、`p8-intake-restored-evidence-20261102.py`；原文件换行归一化SHA256为`ca8a2366cf6d51b5225044ae2e36b223d9f95c7f702845b80f857167008c4ad8`，本轮再次确认完全一致。导入失败的两个批次`p8-closeout-regression-20261102`和`p8-closeout-browser-second-20261102`不计通过，隔离库已清理。

## 原八项验收矩阵与未闭合范围

| 原任务 | 本轮证据 | 仍需闭合 |
|---|---|---|
| 1 四业务表单/自然语言同契约、切换清理 | 后端路由/schema、组件、四业务补正确认页面 | 自然语言跨四业务完整真实页面组合尚不足 |
| 2 服务端能力与职责工作台 | schema契约、OPA、P0/P1、对象actions、真实停用清空 | 跨授权部门的所有动作投影需更细验收 |
| 3 时间线/DAG/关口/批准范围 | 原11探针全绿、受控Promise竞态、可信退款金额和无付款主管范围 | 异常负责人和差异说明仍有技术状态/标识 |
| 4 交接/采购事实完整 | P6接收裁剪及四系统摘要、P7采购基线回归 | 零资源/缺权/失败等摘要的全部真实场景矩阵未齐 |
| 5 自动更新、续读、撤权 | 单循环竞态、能力刷新、真实停用页面、原键恢复 | 最终页面批次含失败须复跑，不能笼统计全绿 |
| 6 受限Trace与安全业务显示 | Trace/Memory/审计/对账代次与撤权清理组件测试 | 纯播放中的持续权限复验仍需补强 |
| 7 拒绝、补正、接收、取消、人工处理 | 持久补正、原因绑定取消、原对账/Saga回归 | 已发生效果的通用补正仍拒绝新建，未实现安全剩余差异再确认；退款补正页面新验收待定 |
| 8 桌面/移动/字段错误/防重复 | 移动采购补正、422输入定位、组件/类型 | 完整五角色最终页面矩阵与视觉复核待汇总 |

本报告明确更正“本地P8全部通过/无剩余阻塞”的任何推断。P7既有通过基线保留，
不以P8页面修复扩大资金权限。最重要未完项是**部分成功后的通用补正闭环**：
当前拒绝换键重建避免重复账号/订单，但拒绝本身不是实现原规格。必须沿原收据
完成对账、构造合法剩余差异及新确认批准，不能仅改提示语宣布通过。

## 17:32 续验与本轮额外修复

原21项浏览器批次 `p8-closeout-browser-sixth-20261102.log/xml` **21 passed，1362.82s**，无skip/xfail，隔离库已清理。使用 `p8-closeout-build-sixth-20261102.log` 构建。包含员工、主管、HR、财务、安全，及受限接收人；P5普通/高危分关、独立回滚、P6离职接收/重启/转岗双部门与恢复、P7低高额采购/原键跨日恢复/修订/全额退款、P8四业务补正/退款补正/网络断开/停用撤权/拒绝/原因取消/人工核对。

此前 `p8-closeout-browser-fifth-20261102` 为15通过4失败，不能记整批通过。四项失败分别是审批锁忙重试、旧财务关口文案、旧取消终态文案、阶段停止后对账入口消失。前两种文案修正只匹配真实页面，终态/收据/余额断言保留；审批重试使用同一操作键。对账缺陷是新发现的真实业务接入问题：`stages.stop`保留逐步骤事实却把journal汇总改为blocked，旧对账服务只认执行失败枚举。现在按已停止状态及真实尝试事实识别待核对，仍核对原键、计划、参数和供应方收据；不改journal、不重试写操作、不把人工结案当原业务成功。

`p8-manual-refund-page-second-20261102` 保留1失败1通过；诊断页 `tmp/p5-browser/p7-d88924da50/02-browser-manual_resolve-security/browser.json` 记录了按钮缺失的原现场。修复后的真实结案在 `tmp/p5-browser/p7-f81749a98b/02-browser-manual_resolve-security/`，原失败journal及供应方状态完全相等。

新增结果（均为本次实际运行）：

| 批次 | 结果 | 边界 |
|---|---|---|
| p8-closeout-affected-fourth-20261102 | 73 passed / 10 failed，1567.76s | 10项为修复前导入的ledger对账缺陷，原失败保留；下述40项覆盖其全部失败用例 |
| p8-stage-stop-reconciliation-20261102 | 40 passed，32.93s | 真实PG/OPA/供应方对账、Saga；另含明确故障替身的协议单测 |
| p8-refund-correction-20261102 | 30 passed，302.08s | 8项P8补正、22项P7操作；原付款锁与退款幂等 |
| p8-inventory-projection-matrix-20261102 | 2 passed，23.28s | 真实盘点快照：非空、确认零资源、缺权、未知；实际不可达OPA依赖故障不显示零资产 |
| p8-managed-scope-actions-20261102 | 16 passed，28.05s | HR在其他部门但授权管理目标部门；撤销范围后读取和写入均403；真实schema与能力接口 |
| p8-authorization-regression-final-20261102 | 67 passed，146.86s | P0/P1授权闭包、角色范围、申请列表摘要、预览授权 |
| p8-closeout-web-twelfth-20261102 | 19文件102 passed | 组件API替身只证明UI；包括受控Promise、确定时钟、DAG乱序/无效依赖 |
| p8-closeout-types-tenth-20261102 | 通过 | vue-tsc --noEmit |
| p8-closeout-build-seventh-20261102 | 通过 | 最新构建；其真实页面复验另记 |
| p8-closeout-opa-sixth-20261102 | 73/73 passed | 真实OPA CLI |
| p8-closeout-lint-ninth / format-ninth | 通过 / 422 files already formatted | Ruff全仓；后续变更另复验 |

追加修复包括：Trace每5秒重新授权读取，撤权清空并停止读取，迟到响应不能覆盖下一身份；补正组件切申请/身份清空字段并拒绝旧响应；人员补正关联打开具体新版本；人工退款审核结果清理已完成的补正输入；采购状态改为业务文字，退款收据与席位交付区分；DAG按真实依赖而非数组顺序分层，缺失/循环依赖明确报错、不伪造执行顺序。原DAG分组测试保留颜色和原分组ID关联断言，显示文案改为业务编号。

新增DAG无效依赖用例第一次因参数化夹具将数组展开成对象导致2失败100通过（`p8-closeout-web-eleventh-20261102.log`）。修正夹具容器后102项通过，未改变无效图不得显示可执行节点的断言。Ruff/Prettier首次格式失败日志均保留；仅格式化其列明文件。

以下命令均已运行；继续运行时必须更换输出文件名，不能覆盖本次原件：

```powershell
$env:PATH="$env:LOCALAPPDATA\Programs\opa;$env:PATH"
uv run python -m scripts.verify_integration tests/p8_browser_acceptance.py tests/p7_browser_acceptance.py tests/p5_browser_acceptance.py tests/p6_browser_acceptance.py -v --tb=short --junitxml=tmp/p8-closeout-browser-sixth-20261102.xml *> tmp/p8-closeout-browser-sixth-20261102.log
uv run python -m scripts.verify_integration tests/test_reconciliation.py tests/test_reconciliation_integration.py tests/test_saga_integration.py -v --tb=short --junitxml=tmp/p8-stage-stop-reconciliation-20261102.xml *> tmp/p8-stage-stop-reconciliation-20261102.log
uv run python -m scripts.verify_integration tests/test_p8_inventory_projection_integration.py -v --tb=short --junitxml=tmp/p8-inventory-projection-matrix-20261102.xml *> tmp/p8-inventory-projection-matrix-20261102.log
uv run python -m scripts.verify_integration tests/test_p6_personnel_entry_authorization_integration.py tests/test_p8_workspace_integration.py -v --tb=short --junitxml=tmp/p8-managed-scope-actions-20261102.xml *> tmp/p8-managed-scope-actions-20261102.log
uv run python -m scripts.verify_integration tests/test_authorization_p1.py tests/test_authorization_closure.py tests/test_authorization_closure_integration.py tests/test_role_scope_integration.py tests/test_approval_list_summary.py tests/test_preview_authorization_integration.py -v --tb=short --junitxml=tmp/p8-authorization-regression-final-20261102.xml *> tmp/p8-authorization-regression-final-20261102.log
```

所有数据库批次仍只使用scripts.verify_integration创建的随机自有库并head→base→head；没有访问业务库或直接写库制造办理结果。UI竞态单测使用API替身，集成测试部分使用ASGI调用真实应用和供应方，浏览器批次使用真实HTTP以及MCP stdio写操作；这些边界不能混称。

### 原十个失败点逐项复验

原样复现文件 `tmp/p8-workspace-initial-repro-20261102.log`：10失败，退出清理正例1通过。未编辑原探针；最近完整原探针运行 `p8-closeout-probes-sixth-20261102.log/xml`：11通过。此表仅证明这些UI缺陷关闭，不代表原P8八项自动全部完成。

| 原失败点 | 当前结果/额外证据 |
|---|---|
| 真实可读系统字段使资产入口可见 | 通过；真实WorkspaceCapabilities生成schema与HTTP契约测试 |
| 刷新重新获取能力 | 通过；停用真实页面自动清空 |
| 对象撤权清详情/动作 | 通过；HR跨部门授权范围撤销后真实读写403 |
| 同ID详情替换只保留一个事件循环 | 通过；受控Promise/时钟组件测试 |
| 交叠事件不能回退游标 | 通过；去重排序与无进展页测试 |
| 采购财务关口标题 | 通过；真实高额主管确认后独立财务付款 |
| confirmation_only无资金效果解释 | 通过；保留P7零资金首关断言 |
| 无quotes退款仍展示真实金额 | 通过；全额退款与退回补正真实页面 |
| 内部切业务清旧事由 | 通过；字段/预览代次保护 |
| 自然语言转岗保留服务端类型 | 原探针通过；追加真实#new办理发现隐藏链接及“转岗+职责交接”分类问题，另行修复复验 |
| 退出清理正例 | 持续通过 |

### 五身份和可重复业务证据

`tmp/p5-browser/`下本次21项通过批次的目录（每个均有实际页面请求清单、截图；verification.json记录业务核对）：

- 员工/主管/安全：`success-b924f55eaa`（普通及高危入职、进程重启、各关批准前后效果）、`failure-c2b36c6f90`（保留既有账号、原收据约束的独立回滚）。
- HR代办、员工及跨部门拒绝：`delegated-15118f59ed`。
- 员工/HR/接收人/主管/安全/财务的离职交接：`p6-offboarding-success-7a283057c8`，停用接收人后保留原效果：`p6-offboarding-blocked-3b4f4043c8`。
- 转岗原/目标部门主管确认及恢复：`p6-transfer-success-e5dd59b3e9`、`p6-transfer-recovery-4e1ad0ba22`。
- 采购员工/主管/独立财务：`p7-32dce15378`，3笔订单/3席位/1退款，余额8994700分；首关没有资金效果，日志含真实MCP握手、工具目录和付款/绑定/退款调用。
- 跨日已付款原键恢复：`p7-44175b6915`；无效修订保留原申请：`p7-45a757ea87`；成功修订新批准：`p7-959b06a867`；全额退款原键恢复：`p7-be14847d0d`。
- 退回补正：采购 `p7-e6c7f14ad5`（移动视口），入职 `p8-onboarding-correction-7633f64e93`，离职 `p8-offboarding-correction-d2007aa0cc`，转岗 `p8-role_change-correction-9d60bb37bf`，退款 `p7-1e62efd422`。采购和退款均重新审批并实际执行，人员补正在等待新HR确认阶段，后续完整回收由上述P6场景单独覆盖，不能称这一条补正用例已走完全部回收。
- 原因取消/拒绝与断网重登：`p8-cancel-9cf6af07b6`、`p8-reject-3b8eb8b963`；目录停用撤权：`p8-live-revocation-096df1753b`。
- 安全人工核对并结案：`p7-f81749a98b`。对账只读取供应方，原失败journal和业务资源均不改变。

已实际查看移动采购补正与桌面安全人工结案截图；修复移动页英文状态、DAG技术依赖名后又生成新构建，其重新验收目录另记。上述截图不复制为其他场景的证据。

## 最终补充（17:48）：最新构建、覆盖并集与未完成项

最终构建为 `p8-closeout-build-eighth-20261102.log`，类型检查 `p8-closeout-types-eleventh-20261102.log`，组件 `p8-closeout-web-fourteenth-20261102.log` **19文件104通过**；原探针 `p8-closeout-probes-seventh-20261102.log/xml` **11通过**。Ruff lint/format `p8-closeout-lint-tenth-20261102.log` / `p8-closeout-format-tenth-20261102.log` 通过（422文件），Prettier `p8-closeout-prettier-tenth-20261102.log` 通过，OPA最后运行73/73通过。

`p8-closeout-browser-seventh-20261102.log/xml` 为 **4失败10通过，734.76s**，完整运行、原件保留。新增自然语言端到端路径揭示：#new解析人员业务后提前切模式隐藏确认链接；服务端将“转岗+职责交接”错判离职。分别修复为保留用户可见的核对入口、明确转岗优先于通用交接；两种明确业务同时出现则422要求澄清，不生成计划。采购探针补上实际点击业务核对链接及明确确认用途的步骤；第四个失败是全额退款脚本仍按英文blocked定位已改为中文的列表，修正定位，唯一退款/分录/原键断言不变。

最终修复验证：

- `p8-narrative-type-conflict-20261102.log/xml`：**80通过，26.80s**，真实人员分流HTTP/OPA/PG、职责范围及意图回归。
- `p8-narrative-pages-final-20261102.log/xml`：**3通过，81.62s**。自然语言采购经真实目录/报价/补正/重新审批实际交付（`p7-4efd9babfe`）；自然语言离职（`p8-offboarding-correction-281d8d8420`）和转岗（`p8-role_change-correction-20145cb1d0`）经明确确认生成各自强类型申请，再退回和建立新待HR确认版本。已核对原类型、目标、旧/新ID、空签字及无额外供应方效果。
- `p8-refund-page-label-final-20261102.log/xml`：**1通过，53.71s**，`p7-eb52d0c152`，全额退款成功后按原业务键恢复同一退款，唯一追加分录及余额一致。
- 已查看最终移动采购补正截图 `tmp/p5-browser/p7-4efd9babfe/02-p7-correct-emp/page.png`，中文状态与真实DAG依赖可读，长内容留在可滚动区，操作未被挤出页面。

覆盖并集保存在 `tmp/p8-closeout-evidence-index-20261102.json`：逐例记录所选14个已完成pytest批次、XML SHA256、失败原件与最新结果。以class/name去重后的 **478项最新结果通过、0未复验失败、0skip**。这是上述明确批次的并集，**不是整个仓库全部测试，更不是原P8全部验收通过**。组件104与docs探针11单列，不混入这个计数。实际MCP证据仍来自对应worker日志的初始化、工具目录和完成记录，不把ASGI或报价HTTP计成MCP。

### 最新精确命令

根目录PowerShell，随机自有库创建/迁移/清理由原脚本完成：

```powershell
$env:PATH="$env:LOCALAPPDATA\Programs\opa;$env:PATH"
uv run python -m scripts.verify_integration tests/p8_browser_acceptance.py tests/p7_browser_acceptance.py -v --tb=short --junitxml=tmp/p8-closeout-browser-seventh-20261102.xml *> tmp/p8-closeout-browser-seventh-20261102.log
uv run python -m scripts.verify_integration tests/test_p8_workspace_integration.py tests/test_p6_personnel_entry_authorization_integration.py tests/test_guardrails_intent.py -v --tb=short --junitxml=tmp/p8-narrative-type-conflict-20261102.xml *> tmp/p8-narrative-type-conflict-20261102.log
uv run python -m scripts.verify_integration tests/p8_browser_acceptance.py::test_real_page_return_correction_and_fresh_approval tests/p8_browser_acceptance.py::test_real_page_personnel_return_and_new_hr_confirmation -v --tb=short --junitxml=tmp/p8-narrative-pages-final-20261102.xml *> tmp/p8-narrative-pages-final-20261102.log
uv run python -m scripts.verify_integration tests/p7_browser_acceptance.py::test_real_page_full_refund_recovery_reuses_same_business_key -v --tb=short --junitxml=tmp/p8-refund-page-label-final-20261102.xml *> tmp/p8-refund-page-label-final-20261102.log
uv run ruff check . *> tmp/p8-closeout-lint-tenth-20261102.log
uv run ruff format --check . *> tmp/p8-closeout-format-tenth-20261102.log
& "$env:LOCALAPPDATA\Programs\opa\opa.exe" test policies tests/policies *> tmp/p8-closeout-opa-sixth-20261102.log
```

apps/web目录：

```powershell
npm test -- --run *> ../../tmp/p8-closeout-web-fourteenth-20261102.log
npx vue-tsc --noEmit *> ../../tmp/p8-closeout-types-eleventh-20261102.log
npm run build *> ../../tmp/p8-closeout-build-eighth-20261102.log
npx vitest run --config ../../docs/review_probes/p8_vitest_20261102.config.ts --reporter=default --reporter=junit --outputFile.junit=../../tmp/p8-closeout-probes-seventh-20261102.xml *> ../../tmp/p8-closeout-probes-seventh-20261102.log
npx prettier --check src tests ../../scripts/p5_browser_acceptance.mjs ../../scripts/p6_browser_acceptance.mjs ../../scripts/p7_browser_acceptance.mjs *> ../../tmp/p8-closeout-prettier-tenth-20261102.log
```

### 原八项最终判定（取代上文运行中矩阵的待定状态）

| 原项 | 实现及本次证据 | 未闭合边界 |
|---|---|---|
| 1 四业务同类型契约/切换清理 | 强类型预览确认、四业务真实入口；#new与混合交接反例已修复 | 人员补正后的完整执行在本用例只到新HR待确认，不能用其他P6链路冒充同一链路全部完结 |
| 2 服务端能力及职责导航 | schema一致、逐系统资产能力、对象动作、跨部门HR及撤权16项/80项真实回归 | 无扩大财务权限；当前凭据模型仍是本地合成身份，未接企业SSO（非P8扩展目标） |
| 3 时间线/DAG/关口与解释 | 原缺陷探针全过、真实依赖拓扑、金额/confirmation_only/退款、版本/制度 | 前后差异仍以已有授权投影为限；并非所有业务字段都有完整的人类可读前后值，异常责任人部分仍为跟进职责而非独立持久指派 |
| 4 交接与采购局部事实 | 四系统完整性矩阵、接收人裁剪、订单/逐人席位/退款/原键账务 | 未把单CNY账户当部门预算、多账户或冻结能力 |
| 5 自动更新/断线续读/撤权 | 单循环、游标/去重/迟到响应组件；真实断网/重登/重启/停用清空 | 对象范围撤权和网络迟到组合主要是组件+真实API分层证据，尚缺完整真实浏览器组合场景 |
| 6 受限Trace与安全展示 | 技术JSON按能力显示，Trace定时复验及迟到清理，业务状态/依赖说明 | 少数旧计划说明/资源标识仍按历史快照保留，未重写历史内容 |
| 7 真动作与退回补正 | 拒绝/原因取消/接收/人工核对/四业务无效果补正/退款补正真实通过 | **部分成功/未知效果后的通用补正，只会安全拒绝新建；尚未构造、确认并执行合法剩余差异。此项未完成** |
| 8 桌面移动/字段定位/防重复 | 最新组件104、类型构建、真实五身份与移动证据、422字段定位、原键恢复 | 尚需把上述未闭合业务组合纳入最终页面验收，不能以正常路径截图代替 |

**最终结论仍是P8未完成。** 当前缺口不是PostgreSQL/OPA不可用，也不需要新的开发许可；主要是已发生效果后的跨四业务补正实现和同链路验收尚未完成，以及范围撤权/迟到读取等浏览器组合证据未齐。不得以“安全拒绝”替代剩余差异办理，不得删除此验收、放宽权限或复制签字来宣称通过。没有开展P9或生产上线。

## 后续补充：人员剩余范围与真实撤权组合

后续代码与验证见 [补充报告](p8-personnel-continuation-verification-2026-11-02.md)。本报告此前未闭合的人员补正完整执行、已停止离职/转岗的收据限定剩余差异、真实对象撤权与迟到200响应组合现已有新证据。最新移动离职补正保留2项原交接收据，仅执行3项剩余回收；许可证待处置仍显示部分完成。新前端为106项组件通过，原探针11项通过。

新增回归有一次身份目录503失败，原件保留，隔离与串行复验单列在补充报告；不能将失败批次称作全过。旧478项并集文件保持原样，新证据另存清单。入职/独立采购已有或未知效果后的通用补正、统一详情衔接及部分展示/责任指派仍未闭合，因此本次也不宣布P8完成。
