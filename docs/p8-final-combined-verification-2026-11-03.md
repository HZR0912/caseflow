# P8 最终组合补正与业务解释验证

日期：2026-11-03，Asia/Shanghai。项目：`D:\AI item\caseflow`。仅P8，未开发P9。

本轮最终结论：**P8本次指定范围已完成，未进入P9**。结论依据下面的新运行结果及失败复验覆盖，并非把含失败的批次改称全过。原报告、原失败日志、
探针、已发布制度、迁移、原计划、签字、执行键、收据和账务均保留。起始工作区已有
79项修改、261项未跟踪成果；本报告文件清单仅列本轮增量，不将整个git diff归为本轮。

## 本轮真实缺口与验收边界

| 缺口 | 涉及实现 | 状态转换与验收 |
|---|---|---|
| 入职附带采购退回后被无条件拒绝 | onboarding_continuation、onboarding_p5、procurement/onboarding、预览/提交 | 原申请停止→来源与原收据核对→确认剩余计划→新主管/安全/财务关→worker仅执行剩余动作 |
| 已付/已交付及外部整单来源不能组合续办 | revisions、runtime、stage_provider、preview_auth | 原键未知先核对；已付订单与席位原样保留；外部整单保持人员分配关系 |
| 剩余金额可能混入审批金额/余额检查 | ProcurementContext、approval_service、RequestDetail | 分列原需求审批金额、原已付、本次剩余应付；零元领取仍按原整单进入必要财务关 |
| 交接前后值及对象名称欠缺 | business_changes、personnel、PersonnelPanel | 当前授权投影，区分预演/成功原收据/未知；接收人只见其对象；撤权后更新当前联系人 |
| 已完成主区域仍显示“尚未创建” | RequestDetail | 原warnings不变，折叠于提交时预演记录；当前结果依收据显示 |

普通入职剩余办理与独立采购修订是接手时已存在的能力；原两项后端探针及11项前端
探针不重新列为未修复。最终结果须来自本轮命令，旧报告不计通过。

## 增量契约与兼容性

- ADR0041先行记录组合契约。沿用FastAPI、LangGraph计划、P2阶段审批、P5人事映射、
  P6临时授权关联、P7采购与账务、原Saga/后台任务；未新增平行执行系统。
- 预览和提交携带同一`Correction-Id`。服务端验证租户、原申请人、同一目标人员、
  原计划摘要、逐代补正关系、原执行键和成功收据；新提交及补正后继、审计同事务。
  同键重放同一结果；不同键争抢至多一个后继。新版本不继承签字。
- 新组合上下文可选`approval_total_cents`为原需求审批额与“保留已付+本次应付”的
  较大值。`total_cents`为本次剩余应付。`source_revision.paid_cents`为本入职来源链
  已付，外部整单已付额由`source_demand.total_cents`给出。余额检查仅覆盖未支付动作。
  旧上下文未提供新字段时，序列化不追加null，沿用旧算法。普通无效果入职保持旧确认
  摘要兼容，关系仍由workspace_corrections保存。
- 可信报价追加原稳定`step_id`，供应方按步骤而非剩余数组下标取报价；移除order_1
  后order_2仍绑定自己的报价。预览、确认摘要、提交、实际worker用同一剩余计划。
- 账号/邮箱/权限/工单/订单/席位均检查成功原收据及当前归属。已交付席位占用保留；
  原已付报价失效不触发重付。未知和部分未知结果先按原键核对；明确拒绝仅在原键
  无成功收据且有供应方拒绝流水时进入剩余范围。失败不会自动退款或回收原有资源。
- 新的业务名称投影只增加受控字段，不放宽Trace或返回原始快照。当前联系人是合格
  候选而非已分派任务。完成条目的原确认人、持久HR签字和旧计划warnings不改写。
- 无数据库结构变化，**本轮没有新增迁移，也未修改历史迁移**。原十代来源链上限保留。

## 本轮修改文件

后端：
`apps/api/main.py`、`apps/api/approvals.py`、`apps/mockcorp/authorized_preview.py`；
`core/graph/onboarding_continuation.py`、`onboarding_p5.py`、`corrections.py`、`stages.py`、
`approval_service.py`、`business_changes.py`；
`core/procurement/onboarding.py`、`revisions.py`、`intake.py`、`runtime.py`；
`core/tools/preview_auth.py`、`stage_provider.py`；`core/access_lifecycle/personnel.py`。

前端：`apps/web/src/App.vue`、`RequestForm.vue`、`RequestDetail.vue`、`PersonnelPanel.vue`、
`workflow.ts`、`CorrectionPanel.vue`、`ProcurementWorkspace.vue`；组件断言在`apps/web/tests/stages.test.ts`、`workspace.test.ts`、`personnel.test.ts`、`procurement.test.ts`。

测试/证据：`tests/test_p8_paid_continuation_integration.py`、
`test_p8_paid_controls_integration.py`、`test_p8_handover_values_integration.py`、
`p8_paid_browser_acceptance.py`、`p8_paid_worker_barrier.py`、`p8_handover_browser_acceptance.py`；
`scripts/p5_browser_acceptance.mjs`、`p6_browser_acceptance.mjs`、`p7_browser_acceptance.mjs`。
文档：ADR0041、ADR索引、本报告、验证选择清单JSON、README当前进展说明。

## 环境、命令与真实/替身边界

使用原有15432 PostgreSQL、16379 Redis隔离容器；未启动/迁移5432原业务库，未改变
原`caseflow-worker-1`。所有数据库批次经scripts.verify_integration创建随机
caseflow_verify_*，head→base→head至0031，finally仅删除该批自己的库。

```powershell
$env:PATH=(Join-Path $env:LOCALAPPDATA 'Programs/opa')+';'+$env:PATH
$env:DATABASE_URL='postgresql://caseflow_verify:isolated_verify_only@127.0.0.1:15432/postgres'
$env:REDIS_URL='redis://127.0.0.1:16379/0'
$env:PLANNING_PROVIDERS='[]'
```

未调用付费模型。组件使用模拟API返回值，只证明组件契约与竞态。合成MockCorp目录、
账户、组织和初始余额不是生产供应商。集成测试使用真实PostgreSQL/OPA；改价、报价
过期、低剩余余额及明确拒绝测试使用同进程实际供应方HTTP/ASGI与真实数据库，显式
同步合成目录/时钟或注入失败，不能宣称这些调用经过MCP。其余需从worker实际
`mcp_initialized`、`mcp_tools_listed`、`mcp_tool_completed`日志确认MCP传输。
真实页面使用Edge、实际API/worker/供应方进程、PG/OPA/Redis，不截获或替换业务响应。
响应丢失故障只令测试供应方在真实commit后退出，随后实际杀停和重启本批worker。

## 原始失败与最终结果

本轮文件统一以`p8-final-*`新增，不覆盖此前`p8-third-*`、`p8-current-*`等记录。
`p8-final-paid-baseline-20261103.log/xml`复现原两个409失败；
`p8-final-paid-repair1-20261103.log/xml`原探针2通过。后续完整执行发现付款步骤数组
下标问题，已按稳定步骤ID修复；对应full2、order-diagnostic失败保留。

full4与price-diagnostic中改价/余额失败来自测试报价进程与独立MCP目录不同步；已
统一这几例的实际供应方实例。交接角色矩阵曾因复合角色以及执行前撤掉HR签字资格
失败，已把读取角色矩阵与原合法执行身份分开。controls1的撤权例在最终账务检查时
继续使用已撤权财务身份而403，已改用仍授权的管理员读取，业务零效果断言保留。
pages2的付款断点用例在取消后尚未完成原键终止核对就尝试退回，页面没有开放按钮；
调整为先等待服务器确认原键和可补正动作，再走真实补正页面，未删除任何保护。

combined5/edge-diagnostic的明确绑定拒绝例曾重复取消已经终止的原申请，得到
cancellation_already_terminal；收紧例误用PUT而不是已有POST规则发布接口，得到405。
修正测试前置顺序后edge2三例通过（明确拒绝、未付报价过期、规则收紧），没有更改
原探针断言。p7p8与combined5把docs探针加入普通tests列表时未加载tests/conftest，
四例出现fixture缺失；显式`-p tests.conftest`后的original-probes四例全部通过。

真实页面额外发现详情can_return_correction仅覆盖独立采购blocked，遗漏组合采购与
cancelled/expired；现已与原return接口的当前资格检查对齐，补后端能力断言。pages4
付款响应丢失例恢复后已进入补正，但浏览器原生多选按目录顺序先买CI，测试误假定
先买Sandbox而把剩余499900分写成5500分。现按实际订单计算剩余额，保留失败截图。

以下为中间已退出小组的原始记录；单独这些结果不足以宣称完成，最终闭合见后文：

| 本轮批次（tmp/文件前缀，均20261103） | 实际结果 |
|---|---|
| p8-final-original-probes | 原两项+组合两项，4通过，120.17秒 |
| p8-final-edge2 | 3通过，153.23秒 |
| p8-final-projection-negative | 删除/未知对象负例，1通过，41.92秒 |
| p8-final-components3 | 全部19文件115通过，10.63秒 |
| p8-final-oldprobes2 | 原11项前端探针通过，4.42秒 |
| p8-final-opa | 73/73通过 |
| p8-final-paid-build4 | vue-tsc与Vite构建退出0 |
| p8-final-lint5 / format5 / whitespace | 各退出0，444个Python文件格式通过 |
| p8-final-prettier2 | 本轮前端/浏览器脚本格式通过 |

旧退款页面回归发现详情附属数据未加载完时补正按钮已可点，但外层忙状态忽略点击。
CorrectionPanel追加可选disabled输入，采购工作台传递当前busy；既有行为只在加载期间
禁用按钮。新增组件断言实际延迟manual-reviews响应，验证加载结束后一次点击进入来源。
退款原页面复验refund-page2通过，原失败截图与existing-pages失败项保留。

| 后续已退出批次 | 实际结果 |
|---|---|
| p8-final-pages4 | 1通过（部分席位已交付后仅绑定剩余）、1失败（测试预设商品顺序错误） |
| p8-final-pages5 | 2通过，328.20秒：原付款丢响应后真实worker重启续办终态；原账号外部停用阻止新写 |
| p8-final-refund-page2 | 1通过，119.21秒：原退款补正页面至唯一退款分录 |
| p8-final-components4 | 19文件116通过，11.92秒，组件API为显式替身 |
| p8-final-build5 | vue-tsc与Vite构建退出0 |

各组已经退出；最终命令、覆盖并集及截图见下文。


## 可重复业务场景与验证定位

1. `test_paid_correction_completes_with_new_independent_approvals[foundation/finance]`：
   可信HR入职+505400分两行采购，分别在基础资源之前及账号已建后的财务关退回；
   相同Correction-Id重新预览、确认、提交，主管/独立财务新签字后执行到账号、订单、
   席位、临时授权和追加账务终态。主管确认阶段订单/席位/余额不变。
2. `test_paid_and_delivered_receipts_survive_correction[...]`：分别保留一笔已付、一个
   已交付席位、未付行改价/过期、仅覆盖剩余款的余额、三代补正和明确拒绝。
   每例最终订单/席位各2、购买分录2，旧账号/邮箱/权限/工单/订单/席位内容不改，
   无自动退款。已付报价被置为无效字符串仍须引用原收据，不向供应方再次购买。
3. `test_external_aggregate_demand_correction_keeps_person_allocation`：HR整单999800分
   对应emp/peer；emp退回补正后零付款领取自己的席位，peer独立办理另一席位，
   原整单订单/付款唯一，按整单金额重新经过独立财务。
4. `test_combined_successor_audit_rollback_and_different_key_race`：审计追加故障后
   新申请及后继关联均回滚；不同幂等键竞争只有一个200和一个409；胜者完整执行。
   同键重放及重复审批另有终态/原账务不变断言。
5. `test_combined_new_approvals_stop_current_unsafe_writes[...]`：财务撤权、取消、
   过期、摘要篡改、同人主管+财务、已保留账号外部停用均阻止新增付款。
6. `p8_paid_browser_acceptance.py`：实际浏览器、API/PG/OPA/Redis/worker/MockCorp，
   页面提交、补正、刷新/重登与API/worker重启；原订单提交后供应方退出丢响应，
   原MCP键查询成功后才办理剩余。实际worker日志含execution.receipt及bind_seat调用。
7. `p8_handover_browser_acceptance.py`：桌面预演仓库负责人/工单接收人；执行后移动
   页标原收据确认；HR撤权并重启服务后，顶层/逐项当前联系人消失，原HR签字不变。

额外替身说明：后端部分进程断点由ExecutionService.save抛WorkerExit模拟，不能当作
真实OS进程重启证据；真实重启证据仅来自浏览器独立进程用例。明确绑定拒绝由供应方
apply故障注入生成实际409及拒绝流水；审计失败注入503。过期/篡改只修改该测试新建
申请以验证拒绝，不借直接写库构造成功。删除对象通过供应方事务模拟外部删除；未知
对象用未持久化的合成引用测试投影，不宣称该例为页面业务执行。

## 原P8八项矩阵（最终本轮覆盖）

| 原要求 | 本轮覆盖与实际边界 |
|---|---|
| 1 四类入口/同一契约/切换清理 | workspace组件、原11探针、workspace API；已有普通入职、离职、转岗、采购真实页面和本次组合补正 |
| 2 五类角色/服务端范围 | workspace、角色范围/当前授权回归；员工提交、主管确认、HR确认/撤权、独立财务、安全人工核对实际页面；投影纯角色正反例 |
| 3 时间线/DAG/关口/差异/审批范围 | stages组件、P2阶段回归、组合审批页面；原需求/原已付/本次应付分列；业务差异preview/receipt/unknown；历史warnings折叠 |
| 4 交接/采购事实 | 人员盘点中文摘要与辅助版本、受控仓库/工单名称与交接前后值；实际订单、交付、余额、分录和独立退款页面 |
| 5 自动更新/恢复/撤权 | timeline游标组件/后端；真实scope迟到响应、目录撤权、断线/重登、API/worker重启；原键未知先查收据 |
| 6 受限Trace/受控信息 | Trace与业务值组件/后端；白名单投影不返回原始快照，跨部门与接收人裁剪测试；标识/版本/收据放辅助详情 |
| 7 真实业务动作 | 原拒绝/取消/退回/接收/人工处理页面；组合剩余补正和退款补正完整终态；后台状态驱动，无前端成功伪造 |
| 8 桌面/移动/错误/防重 | 116组件、原11探针、类型构建；直接采购/聚合/剩余交付移动页与交接桌面页；来源加载及忙状态禁用，业务错误中文下一步 |


## 最终完整批次与失败关闭

以下全部为本轮`p8-final-*`新结果。**574个去重用例最终均有通过记录**，
其中真实浏览器22例；无剩余失败、error、skip或xfail。不是一次574项全绿的单批次。
逐例归并见`tmp/p8-final-verified-union3-20261103.json`：以`classname::name`去重，
保留每批原结果，后续复验关闭前批同一用例失败。旧`p8-final-coverage-20261103.json`
曾引用早期报告，仅作历史保留，**不作为本次验收依据**。
当前`uv run pytest tests --collect-only -q -k p8`收集67项，全部包含在本次通过并集中；
收集本身不是通过证明。选择并集是P8完整测试、受影响P2/P4/P5/P6/P7、供应方及账务，
不是仓库全部1166项测试，更不是P9整体验收。

| 批次 | 原始运行结果 | 关闭说明 |
|---|---|---|
| p7p8 | 153通过、1失败、4夹具错误；2012.34秒 | 普通无效果入职摘要兼容由combined6关闭；原探针夹具错误由original-probes关闭 |
| p4p5p6 | 124通过；5092.73秒 | 包含生命周期、跨部门转岗、P5入职/补偿/断点、P6到期回收 |
| provider | 250通过；5393.60秒 | 阶段执行、真实MCP、供应方资源版本、授权闭环、幂等/账务；其中MockCorp单元用MemoryStore替身 |
| combined5 | 16通过、2失败、4夹具错误；1037.44秒 | 两个测试调用错误由edge2/combined6关闭；含角色投影矩阵通过 |
| combined6 | 30通过；1728.40秒 | 最新组合、权限控制、旧补正全文件；resource_changed新增参数单列pages5 |
| original-probes | 4通过；120.16秒 | 未修改原探针，加载tests夹具 |
| projection-negative | 1通过；41.92秒 | 已删除与未知对象不混为空值 |
| pages3 | 5通过、1失败；1460.18秒 | 原返回按钮能力遗漏由pages4/5关闭 |
| pages4 | 1通过、1失败；388.48秒 | 部分交付成功；商品顺序预设错误由pages5关闭 |
| pages5 | 2通过；328.19秒 | 真实MCP付款丢响应后重启到终态；原账号变化禁止新付款 |
| existing-pages | 15通过、1失败；1644.63秒 | 旧退款按钮加载竞态由refund-page2关闭 |
| refund-page2 | 1通过；119.21秒 | 原付款/退款关联、两关审批与唯一退款分录 |
| handover-pages4 | 1通过；149.50秒 | 最新中文盘点、原收据前后值、HR撤权后顶层和逐项联系人 |

最终前端：components5 **116通过/19文件，10.27秒**；oldprobes3 **11通过，4.59秒**；
build6类型检查+构建退出0。OPA73/73；lint6、format6（444文件）、whitespace2退出0；
prettier3/4覆盖本轮前端及浏览器脚本全部通过。历史失败日志全部保留。

## 精确命令与选择清单

工作目录为仓库根目录，环境前缀见前文。所有数据库命令均为：

```powershell
uv run python -m scripts.verify_integration <选择清单参数> -v --tb=short --junitxml=tmp/p8-final-<批次>-20261103.xml *> tmp/p8-final-<批次>-20261103.log
```

`docs/p8-final-verification-selections-2026-11-03.json`记录上表每批的完整参数数组；
大组仅将相同文件集合排序展示，原JUnit记录实际执行顺序。复跑须换新的输出名称，
禁止覆盖本轮原件。combined6收集时尚未加入resource_changed，故当批30项，新增项在
pages5独立通过。所有批次无`-x`中断，无skip/xfail。

其他实际命令（前端在apps/web目录）：

```powershell
npm test -- --reporter=default
npm run build
npx vitest run --config ../../docs/review_probes/p8_vitest_20261102.config.ts --reporter=default --reporter=junit --outputFile.junit=../../tmp/p8-final-oldprobes3-20261103.xml
opa test policies tests/policies -v
uv run ruff check .
uv run ruff format --check .
git -c core.whitespace=cr-at-eol diff --check
npx prettier --check src/App.vue src/RequestForm.vue src/RequestDetail.vue src/PersonnelPanel.vue src/CorrectionPanel.vue src/ProcurementWorkspace.vue src/workflow.ts tests/stages.test.ts tests/workspace.test.ts tests/personnel.test.ts tests/procurement.test.ts ../../scripts/p5_browser_acceptance.mjs ../../scripts/p6_browser_acceptance.mjs ../../scripts/p7_browser_acceptance.mjs
```

## 最终真实页面和MCP证据

所有路径相对仓库，目录内保留各步browser.json、page.png、verification.json及进程日志。
人工查看最终截图，确认历史预演折叠、零付款仍有财务关、交接中文值与撤权联系人。

| 路径 | 内容 |
|---|---|
| tmp/p5-browser/p7-07732b0263 | 无效果退回直购，桌面提交至最终完成 |
| tmp/p5-browser/p7-c6b99de8bc/08-browser-observe-emp/page.png | 已建账号退回，移动终态与历史预演区域 |
| tmp/p5-browser/p7-f6fa4cad62/10-browser-observe-emp/page.png | 原订单提交丢响应、真实worker/API重启后剩余付款完成 |
| tmp/p5-browser/p7-e8b7b387b0/10-browser-observe-emp/page.png | 原已付505400分、仅一个剩余绑定、零元、重新独立财务批准 |
| tmp/p5-browser/p7-c02a392a8f/09-browser-observe-emp/page.png | 外部999800分聚合需求引用、移动零元领取，整单关联保留 |
| tmp/p5-browser/p8-final-handover-590c72fcb5/p6-05-observe-lead/page.png | 桌面中文盘点与交接预演、当前合格联系人 |
| tmp/p5-browser/p8-final-handover-590c72fcb5/p6-08-observe-lead/page.png | 移动页原收据确认，HR撤权并重启后当前联系人更新，旧签字保留 |
| tmp/p5-browser/p7-3cc2c05de5 | 修复后原退款补正全链路 |

`p7-f6fa4cad62/worker-fault.log`记录实际供应方提交后断传输；`worker-restarted.log`
记录`mcp_initialized`、`mcp_tools_listed`和`mcp_tool_completed tool=execution.receipt status=200`，
以及之后的实际money.create_order/bind_seat执行。其他成功浏览器目录也保留实际worker
MCP日志。ASGI报价/业务HTTP和组件API替身不计作MCP证据。

## 兼容性边界、未完成项和下一阶段

本轮指定P8范围没有遗留失败。来源证据未知、缺失、当前资源归属冲突，仍进入原键
核对/明确待处理流程；这是执行前置条件，不代替已验证的可完成组合路径。无合格当前
联系人显示待配置/指派，不创建虚假任务。退款仍须独立批准；不回写原余额快照。

本轮无追加迁移需求，无策略或已发布制度内容变更；沿用0031数据库结构及现行OPA、
P5/P6/P7契约。生产部署需API/worker/前端采用同一增量版本，保留服务端加密配置与
历史checkpoint。本次只在隔离随机数据库、合成MockCorp中验收；未访问真实付费供应方，
未证明生产目录/真实模型质量。15432/16379复核可用，5432/6379仍不可用；未改变原worker。
P9整体验收、生产部署及真实供应商接入不在本次范围，留待用户另行指定。


交付时再次执行原11项前端探针，`p8-final-oldprobes4-20261103.log/xml`为11通过。
41个增量文件的最终SHA256位于`tmp/p8-final-source-manifest-20261103.json`，便于核对
报告所对应的工作区内容；未提交或暂存用户既有成果。所有数据库批次均正常进入finally
并记录本批自有随机验证库已删除；失败批次同样保留原始输出，未清理其他数据库。
