# D6 离职、转岗与临时授权助手验收

日期：2026-11-08，Asia/Shanghai。结论：**D6 未通过，不具备进入 D7 的验收条件**。实现、确定性业务安全验收、四个真实模型 API 样本和离职真实模型页面已有证据；转岗真实模型页面未完成，临时授权真实模型页面在真实回收后的原申请终态检查失败。等待原终态的脚本已修复并完成零收费复验，尚无预算内的修复后模型页面通过结果。D5 final 已通过，本次没有启动 D7，也未操作真实企业资源。

## 实际可用流程与实现

自然语言目标由真实模型按 D3 协议查询 `people`，再引用人员观察查询 `personnel_context`。当前授权目录、HR、四系统盘点、岗位模板和接收资格决定可选范围。模型只选择实际 ref、服务端资源/候选索引及用户原文时间片段。服务端把通过校验的候选编译为持久草稿；页面原样采用草稿进入 D2 proposal、实际 preview、明确确认和幂等提交，再进入原 P6 的 HR、接收本人、双侧部门及适用独立审批。模型不批准、不执行，不替接收人确认。

主要实现为 `core/assistant/personnel_context.py`、`personnel_goal.py`、`personnel_proposal.py`、D3 protocol/queries/model/reasoning/runs、D2 adapters/service、`apps/api/assistant.py` 和 `apps/web/src/PersonnelAssistant.vue`。原 P6 仅扩展 `temporary_access`、`access_expires_at` 的兼容字段和必要绑定；来源字段在进入原流程前由 `original_intake()` 剥离。业务切换使旧方案失效，并要求对应业务会话，旧确认不能跨目标使用。

离职继续原封禁前重验和已执行效果保留。转岗展示可信源/目标模板及保留、撤销、新增集合，目标权限通过独立 new_access 审批和 grant。临时授权保留原部门、岗位、身份与既有权限，只新增独立成员实例及对应 grant；相对时间按观察时的服务端时间和 Asia/Shanghai 解释，页面展示具体时刻。原 worker 处理到期，无定时收费模型调用。

迁移 head 实查为 `0034_onboarding_batches`，本次无新迁移，无历史迁移修改，字段使用已有 JSON。设计与兼容边界见 `docs/design-decisions/0050-personnel-assistant-evidence-and-temporary-grants.md`，逐项映射见 `docs/d6-acceptance-matrix-2026-11-08.md`。

## 验证结果

| 验证层 | 实际结果 | 命令证据 |
|---|---|---|
| D6 完整确定性业务/安全 | 14 passed / 0 failed / 0 errors / 0 skipped | d6-final-deterministic-r3 |
| D2/D3/D4/D5 兼容完整组 | 79 passed / 0 failed / 0 errors / 0 skipped | assistant-regression-r2 |
| 原生命周期完整 109 项批次 | 108 passed / 1 failed / 0 errors / 0 skipped | lifecycle-regression-r1 |
| 收尾原生命周期完整组复验 | 109 passed / 0 failed / 0 errors / 0 skipped | lifecycle-regression-final-r2 |
| 受影响生命周期核心整文件复验 | 14 passed / 0 failed / 0 errors / 0 skipped | lifecycle-core-final-r1 |
| 修复后原转岗/双范围/转移边界完整组 | 20 passed / 0 failed / 0 errors / 0 skipped | role-change-regression-final-r1 |
| 原 expiry 与 expiry races 完整组 | 9 passed / 0 failed / 0 errors / 0 skipped | expiry-regression-final-r1 |
| 最终三条零收费模型替身页面整组 | 3 passed / 0 failed / 0 errors / 0 skipped | deterministic-browser-r6 |
| 受保护账号页面 | r2 中对应节点 passed，整批另有临时到期失败 | deterministic-browser-r2 |
| Python 非 integration 单元 | 696 passed，705 deselected | python-unit-final-r4 |
| 前端单元 | 158 passed / 25 files | frontend-final-tests |
| 前端类型检查与构建 | vue-tsc + vite build，exit 0 | frontend-final-build |
| OPA 策略 | 73/73，exit 0 | opa-tests-final-r2 |
| 相关 Python 静态/格式 | exit 0，49 files；最后页面等待补充单独复核 exit 0 | lint/format-final-related-r5、browser-expiry-fix-* |

各实际 argv、开始/结束时间、退出码和逐例 JUnit 在 `tmp/d6-20261108/command-index.json`；原始 `.json/.log/.xml` 均保留。没有 skip/xfail，没有删除旧断言或放宽审批。组间节点重叠不累加为唯一用例；selections 的 `unique_nodes` 对同一节点列出所有批次结果。`lifecycle-regression-r1` 没有记作整组通过。

全仓 Ruff/格式仍失败于历史 `docs/review_probes/test_d3_evidence_review_20261106.py` 的 12 个问题及该文件格式；OPA 格式仍有历史 `tests/policies/procurement_test.rego` 差异。相关文件检查通过，未修改无关历史文件刷绿。项目未配置独立 Python typecheck，类型检查按当前前端工具链执行。

## 四个真实模型 API 样本

四个独立任务均为 `deepseek/deepseek-flash`、mode=model、status=completed，实际使用 people/personnel_context 两次工具和三次模型响应，finish_reason 均为 stop，schema 均 validated。完整离职、转岗差异和临时授权候选引用 e1.0/e2.0；受保护离职有实际阻塞、无 candidate，并据实停止。阻塞理由逐项映射到真实上下文 ref，未要求阻塞任务生成可执行方案。四例建议前后 MockCorp 状态相同，没有未经确认的业务效果。

证据为 `tmp/d6-20261108/api-final-r5/`、`final-api-summary.json` 及两个 `api-final-*-r5` 命令批次。协议为 **ASGI API、真实模型 HTTPS、PostgreSQL、OPA、MockCorp ASGI inventory**。这部分不声明 MCP 或浏览器通过。

## 真实模型页面与实际业务状态

离职页面通过，证据目录 `tmp/p5-browser/d6-model-offboarding-1205cf7a23/`。模型轮次 `4518c904-e409-4ff1-ad5d-8e87f4937ef7` 的持久草稿与页面发送的 proposal 请求逐字段相等，`fields_overwritten_by_test=[]`，证据实际进入 preview。确认前和原审批前快照无业务写入。HR 明确确认后，接收人本人接受，lead、security、limited 分别完成原独立关口。最终人员申请 completed、执行 succeeded，未结工单已交接，目标人员全部成员实例已回收，账号禁用，4 条唯一成功业务收据。重复 worker 未增加收据或业务效果。API/worker 重启 PID 和模型关闭后的继续执行、刷新及移动页面均保留。

临时授权真实模型页面证据为 `tmp/p5-browser/d6-model-temporary_access-ac8dd5099a/`。候选、proposal、明确确认、双侧部门审核、独立 new_access、生效 grant 和真实四分钟到期均已执行。到期时实际成员已删除、对应 grant 已读到 expired，既有成员、账号和工单保持。随后脚本立即读到原到期申请 reclaiming，`completed` 断言失败，因此**本条整例不计通过**；当轮未走完唯一到期收据、重复执行和最终刷新断言。

脚本现等待原申请 completed，再重新读取原记录、核对 grant expired、唯一收据和重复执行；原断言保留并增强，没有把 reclaiming 改为成功。修复后的三条完整页面以 `test_model` 模式复验，结果见表。由于原费用守卫拒绝新的完整模型轮，临时授权修复后的真实模型页面没有复测通过。转岗有真实模型 API 和确定性完整业务/页面证据，**没有真实模型参与的完整浏览器通过证据**。

页面使用真实本地 HTTP API、PostgreSQL、OPA、独立 worker 和 MockCorp，没有拦截关键业务响应。盘点经 HTTP，worker 经真实 MCP stdio；离职 worker 日志中有 36 条 initialized/tools_listed/tool_completed 事件，仅据此声明对应 worker MCP 协议执行。模型后关闭 provider 并重启 API/worker，已确认原执行和到期不依赖模型在线。到期使用真实墙钟四分钟，无数据库状态/期限手改；原 P6 历史时间故障夹具单独标注，不冒充页面真实时间证据。

原 P5 grant 的历史台账状态与当前资源事实分别保留。离职页面中旧台账行仍可显示 active，本次按当前成员集合、账号事实和撤销收据核对实际权限，未把该标签当作仍存在的成员实例，也未据此恢复权限；旧台账投影的语义未在本次扩展。

## 失败、根因与复验

历史失败均保留，没有覆盖原日志。早期环境/夹具问题包括 PG 默认端口、重复 seed、收据列、metadata 表名、前端 TEMP 权限和精确选择器；修正后对应组重新执行。模型接收选择失败后增加观察中的明确资源/候选索引，保持精确来源和集合校验；相对期限解析增加合法尾词处理，要求逐字摘取用户时间片段。最终四个真实 API 均已复验。

临时授权的实际业务缺陷由页面 r2 和一分钟真实墙钟探针稳定复现：授权生效后，`role_change.complete()` 用授权前盘点重建范围，删除刚由授予事务登记的目标读取范围，导致到期盘点 incomplete。修复仅在普通转岗调用 retain_scopes；临时授权保留原范围和真实 grant 新登记的精确范围。`temporary-scope-reproduction-r1` 保存修复前失败断言；修复后目标 scope 回归、D6 完整 14 项、原 expiry/races 9 项、一分钟真实到期探针 r3 和完整替身页面通过。之后真实模型临时页面也已确认实际对应回收，末端状态投影等待失败如上，不将业务回收事实等同于整例通过。

页面脚本曾将 additions-only 临时流程错误地按 foundation/access 审批，后又把其 waiting_approval 状态套用到普通离职。付费页面 r5 停在原 foundation 的 waiting_manager。修复后分别等待原关口，零收费整组通过，离职真实模型页面已重新实测通过。最新临时页面失败是 grant 事务早于人员申请完成投影的时序，已改为等待原终态，并保留最终状态/收据断言。

原 109 项批次的唯一失败发生在 `test_handover_then_receiver_inactive_keeps_identity_and_records_transfer` 的准备阶段，尚未进入交接：code 盘点只完成第一页，返回 supplier_unavailable 和后续 cursor，完整性断言正确失败。底层传输的具体异常未保留，不能断言已定位为某个超时或永久修复。此前单例探针和随后完整核心 14 项复验均通过；其他原批次 108 项通过，完整转岗组和 expiry/races 另有完整复验。收尾再次从随机自有验证库完整运行同一109项，最终109 passed、0 failed/errors/skipped，exit 0；未改原断言。原失败证据仍保留，完整复验通过不能证明已定位或永久消除底层传输问题。

助手冷启动 MCP 盘点曾超过 8 秒工具限制而安全停止；零收费探针 MCP 9.7908s、HTTP 5.7636s。页面采用真实 HTTP 盘点与原 MCP worker，未扩大应用每轮 3 次模型、6 次工具、900 输出 token、8 秒工具、12 秒模型和45秒总时限。

## 源码、配置与可追溯交付

HEAD `8c1339d1a0f7e08d51340d28680e9dde09d3411a`，最终相关运行源码 SHA256 `4ea8336ec3ac8b5cd660f01a0128973eb80c727aa93b048e4b4b37cc2b54592e`，含测试/脚本的内容指纹 `0e027bdb9ccb3c2af7e5f4c292346b2606c2311a0085132ef119a7a7e82693a5`。`final-baseline.json` 记录所有相关 tracked/untracked 文件内容指纹、配置文件哈希和原 tracked diff 哈希；Git HEAD 不能替代本工作区内容指纹。

四个 API 样本的全源码指纹为 `462f002db13e33b4ead18e264334155601feedaeec71591f7f2c97abf3e9dee7`。其后运行代码只修改审批执行后的 role_change.complete，API 查询路径未调用此函数。`query-path-consistency.json` 和 `post-api-scope-fix-impact.json` 逐文件、AST 和差异证明查询/模型/编译路径未变，查询路径指纹为 `f0d34e403dd64c2863d073bd5fb94a63dfda4bd417a2284893ad07e7621bb9ab`；配置 dotenv 哈希一致。最终受影响业务已在修复后运行源码上复验。最后页面等待修改只涉及临时页面验收脚本，运行源码未变；报告不把这些不同的全文件指纹称为完全相同批次。

交付入口为 `docs/d6-verification-selections-2026-11-08.json` 与 `tmp/d6-20261108/evidence-index.json`。浏览器索引列出全部成功/失败目录、原截图和脱敏网络记录哈希；verification 保留候选到方案关联、审批、资源前后、grant、收据和重启。模型 attempts 保存模式/模型、finish_reason、usage、选择和预留，不保存密钥或隐藏推理。AGENTS 当前状态追加 D6 结论，保留历史。

所有 DB 验证由 scripts.verify_integration 建立随机自有 caseflow_verify_* 库，head→base→head，只清理本次自有库；未降级演示/业务库。开始及收尾检查 git status -sb，保护原未提交/未跟踪成果，未 reset、clean、提交或推送。 收尾保护自检曾因初始全仓清单与后来相关源码过滤范围不同而误报删除；逐路径磁盘核对初始597个文件均存在，HEAD和历史迁移哈希未变，原失败方法与纠正证据见 worktree-protection.json、closeout-worktree-protection-r1。

## 费用、未完成节点和停止条件

D6 唯一原台账为 `tmp/d6-20261108/model-call-budget.json`，ID `d6-cumulative-fee-capped-20261108`。全部 59 次实际调用，累计保守预留 USD 0.29489850 / 0.30，剩余 USD 0.00510150。全部有 usage，按配置价格的用量估算合计 USD 0.0612528；未取得供应商最终账单，不能把预留表述为实际已付费用。API、页面、失败、重试共用原台账，没有退款、重置、挪用 D3/D4/D5 余额，也未通过改预算规则增加可用额度。

`next-round-budget-preflight.json` 记录原守卫在联网前拒绝临时授权复测和转岗页面，ledger 字节哈希保持，新增联网 0、释放预留 0。按本批观察的参考轮次，两条需 USD 0.01730970 的预留，现缺 USD 0.01220820；未来实际轮次规模仍需调用前检查。这是预留不足，**不声称供应商实际费用已经达到 USD 0.30**。

仍需完成临时授权修复后的真实模型浏览器复测和转岗真实模型浏览器全链。原生命周期完整组收尾复验109/109通过，历史分页异常的底层原因仍未查证，作为运行风险保留。在原累计守卫下，两条模型页面需要足够可用预留；历史预留不自动释放。零收费实现、确定性复验和可追溯交付已继续完成。D6 保持未通过，本次不进入或启动 D7“审批运营工作台与统一业务投影”。
