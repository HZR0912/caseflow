# D5 入职助手与聚合采购验收

日期：2026-11-08（Asia/Shanghai）  
结论：**D5 未通过**。确定性业务、页面和回归均通过；真实模型 API 的有 HR/无 HR 分支在修复前的 r2 通过，普通入职的真实模型浏览器闭环在修复前通过。高额采购真实模型流程在两次诊断性运行后仍未完成，最后一次查询顺序修复没有预算进行真实复测，因此不能把 D5 标为通过，也不能进入 D6。

## 用户问题与可用流程

D5 实现了可信 HR 与岗位模板查证、服务端 Asia/Shanghai 日期解释、明确方案确认、P5 入职执行、P6 到期等待与回收、P7 附带采购、批次逐人会话和 P8 已付/部分完成补正。模型建议只产生只读观察和候选，不直接写 HR、账号、权限、订单或付款。

## 验收矩阵

| 要求 | 对应实现 | 测试与证据 | 结果 |
|---|---|---|---|
| HR、岗位、资源来源、同名和范围隔离 | `core/assistant/onboarding_options.py`、P5 查询与权限链 | `d5-core-closeout` 15/15；`p5-p6-d3-full` 95/95；页面批次证据 | 通过 |
| 日期、期限、岗位、权限和资源修改 | `goal()`、HR/template 版本校验、前端确认 | `d5-post-fix-unit` 22/22、`d5-core-frozen`、页面 HR 修改 | 通过 |
| 普通、高危、未来、附带高额采购 | 原 P5/P6/P7 链、审批和 worker | `d5-browser-closeout` 5/5，含首关 worker 零付款/订单/席位 | 通过（结构化页面） |
| 多人批次、聚合金额、防拆单、部分交付 | `core/assistant/onboarding_batches.py`、P7 demand | D5 核心批次测试、页面 HR+batch、P7/P8 大组 | 通过 |
| 已付、部分完成、原键补正 | P8 continuation、原收据/ledger 对账 | `paid-probe` 2/2、D5 recovery、P8 大组 | 通过 |
| 真实模型有 HR / 无 HR | `scripts/d5_budget.py`、`scripts/d5_model_smoke.py` | `model-api-r2` 2/2，schema/usage/观察和零写入 | 通过（r2 代码状态） |
| 真实模型参与普通入职页面 | `OnboardingAssistant.vue` 模型来源绑定 | `model-browser-r1` 普通通过；来源进入 draft/proposal/preview | 通过（修复前代码状态） |
| 真实模型参与高额采购页面 | 同上，采购候选进入整单方案 | `model-browser-r1`、`model-browser-high-r2` 均未完成 proposal | 未通过 |
| 预算、计数、失败保留、重启续算、并发互斥 | `scripts/d5_budget.py`、旧 SmokeBudget | `budget-unit` 21/21、budget stop proof | 通过 |

## 修改与复现

旧 D5 的 6 次总调用限制已最小移除。D5 使用固定历史台账 `tmp/d5-20261106-153455/model-call-budget.json`，预算 ID 为 `d5-cumulative-fee-capped-20261106`，总上限 USD 0.12、单轮 USD 0.06，任务总调用不设旧的 6 次上限；应用单次最多 3 个模型回合、6 个工具调用和 900 输出 token 仍保留。每次预留写入 attempts，原子替换、进程/线程锁、失败不退款和重启续算均有测试。

先复现了前端异步 catalog 加载覆盖已选人员的问题，组件测试为 1 failed/13 passed；修复为所有读取和草稿恢复完成后再发布 options/batch，修复后组件 156/156、构建通过。真实模型第一次 API 运行中，模型把 people 查询写成 `HR`，有 HR 分支没有查模板；增加 D5 查询指南后，`model-api-r2` 有 HR/无 HR 2/2 通过。高额浏览器第一次因模型引用未保存的 user facts 被 `assistant_fact_source_missing` 拒绝；第二次禁止该事实后，模型在第三次回合继续查询两个 licenses，达到应用 `assistant_model_call_limit`，没有候选。随后加入“先批量 people/catalog，再 templates/licenses，第三次只根据已有观察给候选”的指南，但此时余额不足以预留完整三回合，未再收费调用。

| 运行记录 | 退出码与结果 | 诊断或后续复验 |
|---|---|---|
| `model-link-reproduction` → `model-link-fix` | 1：1 failed/12 passed → 0：13 passed | 模型结果原来未进入编辑器；新增受版本、来源和过期校验的人员/商品带入 |
| `audit` → `audit-recheck` | 1 → 0 | 验收辅助脚本导入路径；未发起收费请求 |
| `d5-core-and-paid-probe` → `paid-probe` / `d5-core-frozen` | 1：重复注册 pytest plugin、收集前退出 → 0：2 passed / 14 passed | docs 探针与 tests 目录拆开执行，原断言保留 |
| `model-api-r1` → `model-api-r2` | 1：1 failed/1 passed → 0：2 passed | people 查询语义修复后真实再次运行 |
| `d5-structured-browser` → `catalog-race-reproduction` → `d5-structured-snapshots` | 1：4 passed/1 failed → 1：1 failed/13 passed → 0：5 passed | 迟到 catalog 初始化覆盖人员选择；组件先复现，修复后完整页面组复验 |
| `model-browser-r1` | 1：普通通过、高额失败 | 高额为 `assistant_fact_source_missing`；缺失的具体 user fact 键未保留，未猜测为某个字段 |
| `model-browser-high-r2` | 1：高额失败、普通未选 | 3 次模型/5 次工具后 `assistant_model_call_limit`；最后顺序指南只有确定性 4/4，未真实复测 |

修改限于 D5 查询指南、模型到编辑器的来源连接、页面初始化、预算适配及验收脚本/测试，没有修改共享 Decision schema、模型适配器、观察协议、P7 采购执行路径、历史迁移或原 P8 探针断言。当前迁移仍为 `0034_onboarding_batches`；原 D4 5 秒报价断言和应用超时保持。D4 于 2026-11-08 通过、D3 r5 两分支通过的前序证据已核对，不以历史失败状态阻止 D5。

补充了不同创建键同时竞争批次的直接复验：一个 200、一个 409，数据库只有一个批次、两个人员子会话和一个 demand，业务快照不变。该用例包含在最终 15 例完整组。模型浏览器脚本另增加失败后业务快照保存；该记录路径尚未通过新的收费失败样本验证，旧失败证据的快照缺口仍如实保留。

## 真实模型证据

当前配置为 provider `deepseek`、model `deepseek-flash`，费率已配置，鉴权只在本地配置中使用，未写入报告。API r2 的有 HR 分支使用 3 calls、2 tools、`prepare_onboarding`、`e1.0/e2.0` 等证据；无 HR 分支使用 2 calls、1 tool，返回待确认问题；两者均为 `mode=model`、`completed`、schema `validated`，确认前快照无业务写入。

真实模型浏览器普通入职证据在 `tmp/p5-browser/p7-63cd5e5ca9/verification.json`，模型观察实际进入 `model_source`、草稿、proposal/preview，随后确认、审批、worker、账号、资源、receipt 和 ledger 均对账。高额证据分别为 `tmp/p5-browser/p7-536c1f2212/d5-00-model_suggest/network-and-result.json`（`assistant_fact_source_missing`）和 `tmp/p5-browser/p7-5328d4861a/d5-00-model_suggest/network-and-result.json`（`assistant_model_call_limit`）。两次失败页面的网络均没有 proposal/confirmation/submission 请求；因断言在建议返回处停止，没有保存完整失败后业务快照，不能据此宣布高额业务通过。

## 页面、MCP 与回归

`d5-browser-closeout` 在最终代码上完整 5/5 通过：普通、高危、未来、附带高额采购、HR 修改与多人批次。页面证据目录含桌面/移动截图、脱敏网络记录、API/worker/供应方日志；高额场景首关审批后 worker 快照保持零付款、零订单、零席位。真正包含 `mcp_initialized`、`mcp_tools_listed`、`mcp_tool_completed` 的目录才标记 MCP 证据，HTTP/ASGI 记录单独保存。

| 最终结构化页面 | 证据目录 | 关键结果 |
|---|---|---|
| 普通 | `tmp/p5-browser/p7-202f004c4a` | 账号、邮箱、岗位资源、ticket、原收据；API/worker 重启及重复执行保护 |
| 高危 | `tmp/p5-browser/p7-5a5cede244` | 独立安全审批前成员资源未写入 |
| 未来 | `tmp/p5-browser/p7-45f0aa55d8` | 服务端具体日期、queued/waiting，worker 生效前业务快照不变 |
| 高额采购 | `tmp/p5-browser/p7-83ccb09a8a` | 首关后零付款/订单/席位；最终 2 单/2 席，金额 505400 分，余额 9494600 分与 ledger 一致，8 步收据 |
| HR 修改与批次 | `tmp/p5-browser/p7-82c853de9b` | 原接口人事/模板 v2、两个人员独立子会话及整单 demand；页面只证实创建关联，实际部分支付/逐人交付由后端完整组覆盖 |

模型 API 测试经 ASGI 路由进入真实模型 HTTP 服务，业务数据使用隔离 PG、真实 OPA 和 MockCorp；不能称“网络 HTTP API 页面”或模型 MCP。真实页面使用 Edge、独立本地 HTTP API/worker/供应方、真实 PG/OPA，模型 HTTP 与执行 MCP 各自记录。ScriptedModel 的 `test_model`、structured 卡片和规则日期解释都单列为 A 类确定性证据；API 为 B 类，模型页面为 C 类。未来/批次关联场景没有执行 MCP 写动作，相应事件计数为零，未宣称其 MCP 通过。

确定性 D5 核心最终完整组为 15/15，P8 失败探针为 2/2，Python 非 integration 单测为 683 passed，前端为 156 passed，Vue/Vite build、D5 Ruff 和格式检查通过。D2/D3/D4/P7/P8 回归为 106 passed；P5/P6/D3 完整大组为 95 passed。各组有覆盖重叠，以上数量不相加为唯一用例数。真实 OPA 1.4.2 的 `opa test policies tests/policies -v` 为 73/73；`opa fmt` 在 `tests/policies/procurement_test.rego` 返回既有格式 diff，文件 SHA 与本轮初始状态一致，未改策略。先尝试容器 OPA 时 Docker npipe 拒绝访问，随后使用集成测试同款本机 `opa.exe` 完成真实测试。全仓库 Ruff 有历史 `docs/review_probes/test_d3_evidence_review_20261106.py` 的 12 个问题，format 也仅该文件未通过；`git diff --check` 报工作区已有 CRLF/尾空白，未扩大清理范围。

主命令如下，完整参数、时间、退出码、日志 SHA、执行前后源码 SHA 及全部失败命令均在 selections 和 `command-index.json` 中，不把收集或中断当通过。

```powershell
.venv/Scripts/python.exe -m scripts.verify_integration tests/test_d5_onboarding_integration.py tests/test_d5_recovery_integration.py -v --tb=short
.venv/Scripts/python.exe -m scripts.verify_integration tests/d5_browser_acceptance.py -v -s --tb=short
.venv/Scripts/python.exe -m scripts.verify_integration -p tests.conftest docs/review_probes/test_p8_paid_continuation_20261103.py -v --tb=short
.venv/Scripts/python.exe -m pytest -m "not integration" -q --tb=short
npm.cmd --prefix apps/web test
npm.cmd --prefix apps/web run build
.venv/Scripts/python.exe -m scripts.d5_model_smoke --approved
.venv/Scripts/python.exe -m scripts.verify_integration tests/d5_model_browser.py -v -s --tb=short
```

上述收费命令仅为本轮已经执行的记录，当前余额不足，不应直接据此启动新收费批次。默认不加 `--approved` 的 smoke 最终预检显示模型和价格已就绪、`network_calls=0`，旧调用次数限制不再阻止续办。

## 预算和代码一致性

最终台账为 23 calls、reserved USD 0.10801980、known usage estimate USD 0.02399490、remaining reservation USD 0.01198020；历史 5 calls / USD 0.01790100 已导入并保留，失败预留未释放。停止证明 `tmp/d5-20261108/budget-stop-proof.json` 记录空 context 单次最低预留 USD 0.00431730，HR 候选最少三次需要 USD 0.01295190，已经超过余额 USD 0.00097170；最终 API+浏览器组下界还缺 USD 0.03551010。该阻塞是累计预留不足，服务、鉴权、PG、OPA、worker 和 MockCorp 均可用。

最终代码 HEAD 为 `8c1339d1a0f7e08d51340d28680e9dde09d3411a`，源码 manifest SHA256 为 `7250354875f40864ed7822599850f2355383b6b947ee1a2a5e744b4389da00ae`，配置指纹为 `1a8ae0ccf26b6f4d333221c9be5f30e5008d306302457bfd35b83baa1d61d02f`。源码、工作区差异、配置及每条命令的指纹见 `tmp/d5-20261108/final-code-fingerprint.json`、`effective-model-config.json`、`command-index.json` 和 `evidence-index.json`。共享 model/protocol/observation/procurement 文件保持不变；`runs.py` 仅在 onboarding 分支增加 D5 指南，兼容证明见 `shared-compatibility-final.json`。两组旧业务大回归启动于最终指南修复前，其覆盖路径未改；最终 D5 核心组和完整页面组均在上述同一源码指纹上重新完整执行。API r2/普通模型页面的源码指纹不同，未合并成最终通过证据。

## 未完成项与下一阶段依赖

D5 的业务验收缺口是最终代码的真实模型复测：需要在同一台账上获得足以覆盖至少三回合高额候选和受影响最终浏览器场景的余额，运行最后查询顺序修复后的高额采购和普通模型页面，并完成最终 API 两分支，确认模型结果再次进入 proposal/preview、整单金额审批、worker 零写入门禁及最终订单/seat/ledger/receipt。最终 API 两分支和浏览器两场景的空 context 预留下界为 USD 0.04749030，比现有余额至少差 USD 0.03551010；实际观察/指南增加输入，实际所需高于此下界，且不保证一次通过。当前不能用 r2 API、旧普通页面和最终结构化页面拼接成“最终真实模型全组通过”。

因此 D5 **未通过**，不进入 D6“离职、转岗与临时授权助手”，也不自动开始 D6。
