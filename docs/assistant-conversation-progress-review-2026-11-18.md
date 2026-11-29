# 办事助手进度复核：C1–C5 与 C6 边界

日期：2026-11-18。依据：`docs/assistant-conversation-plan-2026-11-12.md`（2026-11-13 定稿）、C1–C6 验证报告与清单、关键源码、测试断言和留存日志。历史结果按实际批次列出，不替代阶段验收。源码行号按复核所见记录。

**审查后的处理（2026-11-18）**：下表保留发现时的状态。C1 的查询结果断言和许可夹具已经[补正并复验](c1-recheck-2026-11-18.md)；C5 的多行草稿覆盖问题已经[复现、修复并回归](c5-recheck-2026-11-18.md)。C7 的制度检索已[实现并验证](c7-verification-2026-11-18.md)，C8 本轮[只完成文档步骤](c8-verification-2026-11-18.md)，未运行真实模型。C3 双业务原话冲突和 C6 已退回却不能续办时的提示仍然存在；其余 P3 见原表。

## 审查发现

C1–C5 均有阶段验证记录，但仍有三项 P2：C3 的双业务选择未能接通人员草稿，C5 的点选可能覆盖已有草稿，C1 的正向用例缺少关键断言。抽查范围内未发现 P0/P1。

| 优先级 | 阶段与定位 | 结论与验收建议 |
|---|---|---|
| P2 | C3 · `apps/web/src/AssistantConversation.vue:576`、`:634`；`core/assistant/personnel_goal.py:77`；`apps/web/tests/assistant-start.test.ts:67` | 计划示例「张三离职，同时给李四办入职」选择先办离职后，新会话首轮仍保存整句。人员草稿要求原话只命中当前操作，即使模型选对离职目标，仍会得到 `assistant_personnel_goal_conflict`。组件测试把查证结果替换成成功响应，只验证创建和跳转。应补验点选后能生成合法草稿，并保留原人员业务校验。 |
| P2 | C5 · `apps/web/src/ProcurementAssistant.vue:96`、`:109`；`apps/web/tests/assistant-choices.test.ts:58` | 补齐缺失商品后，原 `ask` 仍在；再点一次时，找不到空行便回退到第一行，可能覆盖先前已选商品。现有用例只验证第一次点击。影响限于本地草稿，点选本身不发送写请求。应覆盖重复点选，确保只改目标行，或在缺项补齐后收起选项。 |
| P2 | C1 · 计划 `:369`；`tests/test_assistant_mixed_step_integration.py:45`；`core/assistant/runs.py:439`；`core/assistant/reasoning.py:172` | 正向用例只验证工具执行前写入的归一化标签和查询元数据，未断言 `observations` 非空、原因不是 `model_protocol_invalid`。夹具第二步给出 `request_quote`，但没有查无可用许可的证据；`tmp/c1-20261113/mixed-final-procurement.log:125` 记录了 `waiting / assistant_no_license_unproven`。应补齐夹具证据和结果断言，区分「查询被记录」和「查询执行成功」。 |
| P3 | C1/C5 · 计划 `:351`；`apps/web/src/AssistantConversation.vue:1184`；`core/assistant/runs.py:109`；`apps/web/src/ProcurementAssistant.vue:293`、`:536` | 计划要求有原因且「未完成或无决定」时兜底；父组件实际要求两者同时成立，且只读 `result.reason`。中断查证可能仅返回顶层 `reason`，采购区仍可能显示旧的等待提示。C5 在有点选项时又会收起表单、抑制失败提示。`apps/web/tests/assistant-mixed-step.test.ts:44` 直接传入 `runFailed=true`，未测父组件判定。 |
| P3 | C4 · `core/assistant/runs.py:541`；`tests/test_assistant_explain_integration.py:72` | 当关键词搜索落空、没有候选且仍有额度时，模型即使已查过空关键词目录，服务端仍可能重复补查。不会突破工具上限，但会增加一次供应方读取和计数；现有用例未覆盖已有空关键词目录结果的分支。 |
| P3 | 既有回归 · `scripts/d3_browser_acceptance.mjs:61`；`docs/c5-verification-2026-11-13.md:127` | D3 `quote_valid` 撤权后，选项 GET 返回 403、页面先清屏时，旧脚本还在等「重新读取」按钮，随后超时。C3–C5 均有间歇记录；C5 两次原样复验一败一过。证据指向脚本时序，未发现清屏失效的证据。C3 采购夹具另有 `identity_directory_unavailable` 503，原样单项复验通过，根因未查明（C3 报告 `:61`）。 |

## 历史证据与适用范围

| 阶段 | 已抽核的证据 | 未覆盖或仍有限制 |
|---|---|---|
| C1 | `tmp/c1-20261113/mixed-final-run.log:124` 记录专项 2 项通过；源码保留 `validated_queries_only` 和被丢弃字段名。 | C1 自身构建记录为 EPERM 失败（`docs/c1-verification-2026-11-13.md:67`）；后续成功构建不能改写这条记录。正向用例的断言缺口见上。 |
| C2 | `core/assistant/runs.py:330` 排除非原话轮次，最多取 5 条、1200 个 UTF-8 字节；`core/assistant/procurement_goal.py:9` 拒绝跨轮拼接片段。`tmp/c2-20261113/integration-green-01.log:133` 为 77 通过、2 失败；修正新增夹具后 `history-green-02.log:114` 专项 11 项通过，原拒绝断言保留。 | 历史参与采购数量和用途的来源核验；离职、转岗仍核对当前轮。以最新表述为准是模型提示；字面核验只证明片段来源，真实模型效果未验证。 |
| C3 | `docs/c3-verification-2026-11-13.md:92` 记录入口集成 17 项通过及分批回归；`tmp/c3-20261113/entry-browser.mjs:20` 对应的页面证据覆盖单业务入口请求顺序、退款提示和输入保留。 | 双业务选择没有从真实服务查证到草稿的页面证据；503 与撤权脚本时序均不记为已修复。 |
| C4 | `core/assistant/service.py:271` 从最近 50 条展示轮次投影 `turn_key`、`kind`、`summary`。`docs/c4-verification-2026-11-13.md:3` 记录集成首批 119 通过、1 失败；按新增补查行为将唯一旧计数断言由 3 改为 4 后定向通过，重复查询分支仍为 1（同报告 `:98`）。双轮说明及历史结论有页面探针。 | 浏览器整批 17 通过、1 失败；撤权场景用原样单项复验补证。未验证模型质量。 |
| C5 | `tmp/c5-20261113/integration-regression-02.log:256` 记录 123 项通过，最终单元 156 项、前端 227 项。`browser-regression-02.log:341` 为 17 通过、5 失败；长编号换行修复后 D6 单独 4 项通过（`browser-d6-wrap-01.log:137`），撤权用例另复验。 | 页面专项覆盖商品、数量、日期、自指和业务切换；人员与岗位点选只有组件层证据。首批未全绿，复验不消除间歇风险。 |

C2–C5 四份 selections 共 117 条命令日志，SHA-256 全部匹配。原 C1–C5 只读复核时，C5 冻结的 10 个文件有 4 个与当时工作树不同：`apps/api/assistant.py` 及 `AssistantConversation.vue`、`ProcurementAssistant.vue`、`PersonnelAssistant.vue`；四者当时均匹配 C6 冻结散列（`docs/c6-verification-selections-2026-11-17.json:295`）。这项比对只说明当时的证据版本，不外推到本轮仍在变动的工作树。批次间用例重叠，数字不加总为唯一用例数。

## C6：验证记录与规格边界

C6 的 `/unfinished` 是只读投影。计划 `docs/assistant-conversation-plan-2026-11-12.md:710` 规定：结果未知归 `unknown`，仍在执行或待审批归 `running`；已停止、存在尚未提交后继的补正记录且通过核验，才归 `resumable`；其余已停止申请归 `needs_return`，只有 `resumable` 返回 `correction_id`。因此，**已经退回补正但补正来源核验失败，也按计划原文归 `needs_return`**。审批类来源核验和回退见 `core/assistant/unfinished.py:155`、`:189`，人员类见 `:308`、`:337`。

页面对 `needs_return` 统一提示「要接着办，需要先由该关口的审批人退回补正」（`apps/web/src/AssistantConversation.vue:944`；计划 `:723`）。已有补正但来源核验失败时，这句会要求重复退回。提示本身不执行退回，也不意味着再次退回可行。此处属于**规格边界**：原状态契约未区分「尚未退回」和「已退回但来源核验失败」，实现遵循了计划。如果要调整提示，应先明确后者的状态与处理指引，保留来源核验和禁止直接续办的约束。

`docs/c6-verification-2026-11-17.md:55` 及留存日志记录：单元 156 项、集成 141 项（另有 1 条既有警告）、前端 237 项；D4 7 项、D5 6 项、指定 D8 3 项通过。抽核的六份最终回归及浏览器日志与 C6 清单散列一致。入职「接着办剩余部分」有 D5 端到端页面证据；采购、离职、转岗的顶部续办入口有组件与集成证据，没有各自的专门浏览器验收。C6 未重跑 D2、D3、D6 浏览器套件，也未调用真实模型（C6 报告 `:111`）。历史通过记录不说明已覆盖上述 `needs_return` 文案边界。

## 并行事项与 C8 门槛

R2「受阻入职申请退回补正」已另行复核：6 项专项和七个文件的 81 项指定回归分别完整通过。证据来自本次新建的测试申请，未证明旧记录中的 `http_409` 已可恢复，也未追溯确认历史扩展改动的审批依据。见 [R2 独立复核](r2-recheck-2026-11-18.md)。R1 自动回滚按原定范围搁置。C7 的独立验证见本报告开头。

C8 的真实模型样本只有在用户明确批准**本批调用次数和金额上限**后才能执行，历史授权不得代用。按计划 `:784`，每条样本最多一次路由加一次查证；计数须包括付费路由，不能只统计会话查证。建议把计划中的每句 3 次解释为含路由的总上限，运行前冻结计数口径和整批上限，达到任一上限即停。样本只到办理单，不确认、不提交，失败样本不重跑。本次只执行第 3、4 步，不对真实模型效果作结论。

操作范围：先执行 `git status -sb`，确认仓库 `main` 领先远端 2 个提交且已有大量本地改动。此次只新增本报告，未修改源码、测试、历史文档或历史证据；未调用外部模型，未运行新测试、未连接数据库，也未做漏洞复现。
