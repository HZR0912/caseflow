# P8 剩余办理与业务值增量验证（2026-11-03）

本文件追加记录，保留2026-11-02报告、2026-11-03独立复核与全部失败原件。
**P8尚不能宣布完成，不进入P9或生产上线。** 已通过路径与仍缺失路径分开列出，
运行中的批次不计通过。工作区原有大量未提交/未跟踪成果；下列清单不是git全部差异。

## 本轮实现及可用流程

- 部分入职：通过Correction-Id证明原申请人、停止的原版本、原计划摘要、执行键和
  供应方成功收据。保留账号/邮箱/任务，只重新确认并审批剩余权限；预演API、普通
  表单和提交均携带同一来源。连续退回逐代证明来源，不复制旧签字或执行日志。
- 人员：通用审批退回由服务器解析唯一人员申请关系，仍由原申请人续办；重新HR
  确认/盘点/部门与接收确认按现有P6执行。阶段主管不因此获得HR权限。
- 独立采购：既有原子revise绑定Correction-Id；已付/已交付订单和席位由原收据证明，
  新计划仅含剩余范围。本次应付额与同一需求已付额分开，审批金额累加；新主管
  确认零资金效果，独立财务批准后才继续。未尝试的后续订单无执行键，不再因读取
  不存在的key崩溃；已尝试且无证明仍拒绝。复用容量按本次待绑定数量核验。
- 原已购未分配/部分交付采购可以由当前合格财务退回补充，保持原blocked事实，
  停止未执行授权。新版本仍重新两关审批。加载原申请期间禁用采购表单，避免
  异步加载覆盖刚选的使用人；跨版本继续保留待复用许可。
- 业务值：供应方预演只输出白名单业务字段；详情区分预演与成功原收据确认的值。
  不输出token、原始身份快照、自由文本或隐藏推理。组件夹具抽自实际授权响应。
- 责任投影：按当前活跃成员、目标范围和已有HR/核对权限列合格联系人；已停用候选
  被排除，不再使其他合法读取人收到403。没有合格人表示待配置，不声称已分派工单。
  最后补充清单逐项的未完成责任联系人：不再保留已撤权的原HR，空缺显示待指派；
  原HR确认和已确认效果不修改。补正字段增加商品/数量/使用人等业务标签。

涉及：`core/graph/{onboarding_continuation,onboarding_p5,corrections,stages,workflow,
business_changes,approval_service}.py`、`core/access_lifecycle/{personnel,presentation}.py`、
`core/procurement/{revisions,operations,intake,delivery,runtime}.py`、
`core/tools/{preview_auth,stage_provider}.py`、`apps/mockcorp/{preview,authorized_preview}.py`、
`apps/api/{main,approvals,procurement}.py`；前端App/RequestForm/RequestDetail/
ProcurementWorkspace/PersonnelPanel/CorrectionPanel/workflow及对应测试和实际浏览器脚本。

本轮未追加新数据库迁移；复用0031及既有采购操作/修订表，不修改旧迁移。
新依据冻结在新版本上下文；旧计划、input_hash、执行键、收据和账务不改写。
契约补充见ADR0040，文档本身不是验收证明。

## 本轮失败记录与修复证据

| 问题 | 保留的失败原件（tmp/） | 后续证据 |
|---|---|---|
| 入职剩余补正409、通用人员补正403 | p8-remaining-repro-isolated-20261103.log/xml：2失败 | p8-current-remaining-probes-20261103.log/xml：2通过，60.98秒 |
| 原来源成功收据只投影id、原邮箱未进入预演读取 | p8-remaining-first-repair-20261103.log/xml、p8-remaining-second-repair-20261103.log/xml仍保留 | p8-remaining-third-repair-20261103.log/xml：2通过 |
| 失效候选使合法详情403 | p8-source-affected-regression-20261103.log/xml：68完成、67通过1失败 | p8-source-correction-final-20261103.log/xml：14通过，含精确失败项 |
| 单个复用席位误要求交付原采购全部库存 | p8-retained-procurement-regression-first-20261103.log/xml：24通过1失败 | p8-retained-procurement-third-20261103.log/xml：25通过、214.63秒 |
| 后续未尝试订单无key造成修订异常 | p8-retained-procurement-second-20261103.log/xml：2通过1失败 | 同上25项，包含两种真实已付/交付断点及原22项操作测试 |
| 页面补正输入被迟到的来源读取覆盖 | p8-retained-procurement-page-third及p8-continuation-pages-fourth原件 | p8-procurement-page-fifth-20261103.log/xml：1通过、127.96秒 |
| 原HR撤权后，未处理订阅明细仍指定原HR | p8-checklist-revocation-repro-20261103.log/xml：1失败、27.34秒 | p8-checklist-revocation-fixed-20261103.log/xml：8通过、68.12秒 |

页面第一/第二批失败因单件未选使用人按既有自用规则自动分配，未形成预期库存场景。
保留原失败，改用两件未分配库存；没有修改自用规则、终态或供应方响应。
采购第三批409进一步暴露真实前端加载竞态，第四批直接断言选人值复现被覆盖，
第五批在输入禁用修复后完成真实链路，未降低订单/席位/金额断言。

## 实际页面证据

- 部分入职：`tmp/p5-browser/p8-partial-onboarding-correction-e5055b4ba0/verification.json`。
  原账号/邮箱/任务保留，新版本只有代码权限动作；主管确认后零新效果，安全批准后
  新收据成功。API/worker重启、刷新重登、390px移动页及业务值区域已验证。
  `07-browser-observe-emp/page.png`已查看；预演与原收据均明确显示权限不存在→读写。
- 部分采购：`tmp/p5-browser/p7-d1bc8be7b6/verification.json`。HR申请两行，主管确认后
  无订单，财务付款2订单/1席位后部分交付。财务退回，HR移动页补充原许可2使用人；
  新两级批准仅新增2席位。API/worker重启后最终3席位、余额8994700分，原2订单
  和2采购分录不变、无退款。原需求金额1005300分，本次应付0，仍保持财务关口。
- 本轮较早通用人员页面：`tmp/p5-browser/p8-partial-offboarding-correction-70a7141d3b`。
  后续完整角色页面批次另记录，不能将旧报告的页面当作当前通过。

真实边界：Edge、HTTP API、PostgreSQL、OPA、独立worker、Redis、MockCorp参与。
供应方是合成企业，不是生产SaaS。页面未拦截/替换业务响应。供应方写操作的MCP
证据限实际worker日志中的`mcp_initialized`/`mcp_tools_listed`/`mcp_tool_completed`；
报价HTTP和ASGI测试不称作MCP。确定性回归使用PLANNING_PROVIDERS=[]，不调用付费LLM。
故障注入测试模拟进程中止/响应丢失；真实供应方效果仍在其事务内产生。

## 验证命令与分组

根目录PowerShell（每批新的日志文件；未使用-x、skip或xfail）：

```powershell
$env:PATH="$env:LOCALAPPDATA\Programs\opa;$env:PATH"
$env:DATABASE_URL='postgresql://caseflow_verify:isolated_verify_only@127.0.0.1:15432/postgres'
$env:REDIS_URL='redis://127.0.0.1:16379/0'
$env:PLANNING_PROVIDERS='[]'
```

凭据仅为本轮自有隔离容器测试值。每个数据库批次均通过
`uv run python -m scripts.verify_integration <下面列出的选择> -v --tb=short --junitxml=tmp/<前缀>.xml *> tmp/<前缀>.log`。
该入口随机创建caseflow_verify_*、head→base→head至0031、最终仅删自有库。
未启动或迁移原业务PG/Redis/OPA；原有业务worker/容器未改动。

- `p8-current-remaining-probes-20261103`：`-p tests.conftest docs/review_probes/test_p8_remaining_20261103.py`。
- `p8-current-p7p8-regression-20261103`：tests/test_p8_corrections_integration.py、
  test_p8_inventory_projection_integration.py、test_p8_workspace_integration.py、
  test_p8_workspace_policy.py、test_p8_business_changes.py、
  test_p8_onboarding_continuation_integration.py、test_p8_procurement_continuation_integration.py；
  tests/test_p7_completion_integration.py、test_p7_edges_integration.py、
  test_p7_initial_replay_integration.py、test_p7_operations_integration.py、
  test_p7_procurement_integration.py、test_p7_recovery_integration.py、
  test_p7_repair_integration.py、test_p7_policy.py。
- `p8-current-affected-regression-20261103`：tests/test_stage_workflow_integration.py、
  test_preview_authorization_integration.py、test_p0_p1_http_closure.py、
  test_p5_onboarding_integration.py、test_p5_reconciled_effects_integration.py、
  test_p6_personnel_integration.py、test_p6_personnel_replanning_integration.py、
  test_p6_role_change_integration.py、test_p6_role_confirmation_integration.py、
  test_p6_transfer_boundaries_integration.py、test_p4_admission_scope_integration.py。
- `p8-current-role-pages-20261103`：tests/p8_browser_acceptance.py中的
  test_real_page_partial_offboarding_correction_preserves_handover（两个参数）、
  test_real_page_transfer_correction_through_receipts、
  test_real_page_scope_revocation_ignores_previously_authorized_response；
  tests/p7_browser_acceptance.py::test_real_p7_pages_low_high_and_unassigned_refund。

tests目录不额外加载tests.conftest；只有docs探针显式加载，未混跑。

前端（apps/web目录）：

```powershell
npm test -- --run
npm run build
npx vitest run --config ../../docs/review_probes/p8_vitest_20261102.config.ts --reporter=default --reporter=junit --outputFile.junit=../../tmp/p8-current-probes-20261103.xml
npx prettier --check src tests ../../scripts/p5_browser_acceptance.mjs ../../scripts/p6_browser_acceptance.mjs ../../scripts/p7_browser_acceptance.mjs
```

根目录：`opa test policies tests/policies`、`uv run ruff check .`、`uv run ruff format --check .`。
原始输出为tmp/p8-current-*；运行结果在下方完成记录中填写，不以collect-only计通过。

## 原八项矩阵与明确剩余范围

| 原项 | 本轮状态与证据边界 |
|---|---|
| 1 四业务输入/切换 | 原11探针及组件复验；通用人员来源已接通。带采购入职补正尚未闭合。 |
| 2 角色职责/能力 | 原能力契约保留，当前责任候选排除失效成员；不扩大财务/HR权限。 |
| 3 时间线/DAG/责任/受控变化 | 已有轮询竞态测试；新增实际预演/收据白名单值。完整对象名称、交接接收人前后值仍需补充。 |
| 4 交接/采购事实 | 新独立采购剩余交付页面通过，不改原账务；人员页面/回归结果另列。 |
| 5 自动进度/恢复/撤权 | 新续办重启、刷新重登通过；权限/迟到响应回归结果另列。 |
| 6 普通业务解释/Trace | 业务值无需Trace；仍有资源标识与内部术语需要完善。 |
| 7 真补正/拒绝/接收/取消/人工 | 两原失败探针关闭；无资金入职多代和独立采购部分交付已实现。附带采购入职剩余流程仍未接通。 |
| 8 桌面/移动/防重/错误 | 新移动页和采购加载输入禁用完成，组件/构建结果另列。不是所有组合均有本次页面证据。 |

具体未完成：`onboarding_paid_continuation_requires_remaining_demand`仍拒绝附带采购的
入职补正，需将原聚合需求、原付款收据和剩余绑定接回同一审批链；不得删除此保护
或用新键重买。多代来源十代上限、未知结果原键核对要求及当前授权检查是兼容边界。
本轮安全拒绝不算功能完成。P8全部通过的历史表述应以本文件的范围限定为准。

## 本批完成记录

| 本轮完整批次 | 实际结果 | 原始输出（tmp/） |
|---|---|---|
| P7/P8后端，包括原22项操作、初次跨日恢复、新剩余入职/采购 | 152通过，1667.85秒 | p8-current-p7p8-regression-20261103.log/xml |
| P0/P1、P2、P4、P5、P6受影响回归 | 131通过，2439.55秒 | p8-current-affected-regression-20261103.log/xml |
| 原两项独立后端失败探针 | 2通过，60.98秒 | p8-current-remaining-probes-20261103.log/xml |
| 五角色页面组合 | 4通过1失败，786.90秒；不是全绿 | p8-current-role-pages-20261103.log/xml |
| 人员两入口精确重跑及部分采购页面 | 3通过，522.16秒 | p8-current-continuation-pages-final-20261103.log/xml |
| 最终完整前端组件 | 19文件110通过，8.88秒 | p8-final-web-20261103.log |
| 原11项前端探针 | 11通过，5.54秒 | p8-release-probes-20261103.log/xml |
| 最终类型检查、Vite构建 | 退出0 | p8-final-build-20261103.log |
| OPA | 73/73通过 | p8-current-opa-20261103.log |
| Ruff lint / 格式 | 通过 / 433文件格式通过 | p8-release-lint-20261103.log、p8-release-format-20261103.log |
| Prettier | 初次未通过；修复采购页面格式后最终通过 | p8-release-prettier-20261103.log、p8-final-prettier-after-labels-20261103.log |
| 责任联系人最后增量回归 | 8通过，68.12秒 | p8-checklist-revocation-fixed-20261103.log/xml |
| 该增量之后完整前端组件 | 19文件110通过，9.91秒 | p8-followup-web-20261103.log |
| 该增量之后类型/构建、lint、格式、Prettier | 全部通过；434个Python文件格式通过 | p8-followup-build/lint/format/prettier-20261103.log |

以上四个后端选择组（152、131、原探针2、最后增量8）累计执行293项，按JUnit
`classname::name`去重为291项，0失败、0错误、0跳过。两项盘点测试重复执行，
不重复计覆盖。完整逐项并集存于`tmp/p8-final-coverage-20261103.json`。
不将页面、组件、OPA或之前重复运行的25/14等小批次混入这个后端并集。
最后联系人投影小改发生在两大批次启动之后，相关读取/撤权/缺权边界由最后8项补验；
不声称两大批次在该小改之后整批重跑。所有本报告启动的验证批次均已退出，
数据库批次均记录`Isolated verification database removed.`。

角色页面失败是等待瞬态waiting_manager，实际服务器已进入waiting_approval/access。
只修正该用例等待持久状态，保留access关、新批准前零效果和最终3条新收据断言；
精确重跑两入口均通过。失败日志和原XML保留，没有把失败状态当作成功。

最终页面命令（同上隔离环境）：

```powershell
uv run python -m scripts.verify_integration tests/p8_browser_acceptance.py::test_real_page_partial_offboarding_correction_preserves_handover tests/p8_browser_acceptance.py::test_real_page_partial_procurement_correction_retains_paid_seat -v --tb=short --junitxml=tmp/p8-current-continuation-pages-final-20261103.xml *> tmp/p8-current-continuation-pages-final-20261103.log
```

新截图/响应证据：

- 人员专页入口：`tmp/p5-browser/p8-partial-offboarding-correction-8f3a9f2221/verification.json`。
- 通用审批入口：`tmp/p5-browser/p8-partial-offboarding-correction-b3c6521cc4/verification.json`。
  两者保留2条原交接收据，仅新增3条剩余回收收据；未发生退款或余额变化。
- 部分采购：`tmp/p5-browser/p7-9cd3e7e2ba/verification.json`；
  `07-p7-observe-hr/page.png`已实际查看，移动页明确展示原需求已付¥10,053.00、
  1个保留席位、本次复用2席零扣款及完成结果，所有原订单/分录不变。
  `worker.log`和`worker-restarted.log`保留本次实际MCP工具调用。
- 双部门转岗：`tmp/p5-browser/p8-role_change-correction-executed-b26a370b29/verification.json`。
- 真实撤权与迟到原响应：`tmp/p5-browser/p8-scope-late-response-df2a3fbc11/verification.json`。

前端最后仅补充补正字段的中文标签（商品、数量与使用人、费用归属等），未改变业务
响应或请求载荷；组件/类型/构建/格式在此之后重跑。页面截图对应此标签增补前版本，
不能声称截图已经验证新增标签。界面仍有部分系统/资源标识的业务解释待完善。

随后增加的未完成清单联系人修复属于读取投影，不改变人员状态机或持久HR确认。
通过实际组织服务撤销HR资格，HTTP读取同时核对顶层候选、逐项联系人、旧持久确认
和供应方状态，证明不再把撤权者指定为下一处理人；未以直接改业务状态绕过流程。
此最终小增量没有另录撤权后的真实页面截图，不用上面的截图替代该证据。

```powershell
uv run python -m scripts.verify_integration tests/test_p8_followup_integration.py tests/test_p6_personnel_entry_authorization_integration.py tests/test_p8_inventory_projection_integration.py -v --tb=short --junitxml=tmp/p8-checklist-revocation-fixed-20261103.xml *> tmp/p8-checklist-revocation-fixed-20261103.log
```

`git -c core.whitespace=cr-at-eol diff --check`通过；原默认diff检查的CRLF诊断保留在
`p8-release-diff-check-20261103.log`，未全库改换行或修改全局Git配置。
