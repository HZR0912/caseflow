# P9 本轮验证报告

日期：2026-11-03，Asia/Shanghai。**P9 在合成组织与 MockCorp 声明范围内完成验收；
最终矩阵 33/33，包含显式失败复验，不是首轮全部通过。** 本轮未验证生产部署或真实商业供应方。

## 工作区与环境

基准 HEAD 为 8c1339d1a0f7e08d51340d28680e9dde09d3411a，工作区已有大量未提交及未跟踪
P0–P8 成果。本轮没有 reset/clean、提交或清理其他成果。工作区摘要与 SHA256 记录在
tmp/p9-workspace-start-20261103.json（记录时已含早期 P9 文件；6 个运行中临时文件无法
读取，已列出，不能据此声称逐字节包含所有临时文件）。最终增量清单另附。

复用 caseflow-p8-verify-pg-20261103 的 15432 和 caseflow-p8-verify-redis-20261103 的
16379；原 caseflow-worker-1 未操作。每个数据库批次由 scripts.verify_integration 随机
建 caseflow_verify_*，head→base→head，finally 只删该批自有库。真实 OPA/API/worker/
MCP/MockCorp 按测试启动独立进程，合成多部门与 employee/team_lead/HR/finance/security/
intern 身份。确定性测试 PLANNING_PROVIDERS=[]，真实模型样本独立运行。

## 本轮增量

- ADR0042、严格 v2 服务验收 DSL、A01–U02 测试与业务不变量映射。
- scripts.p9_demo 复用现有隔离验证器；禁止覆盖输出目录，保存精确选择与命令。
- scripts.p9_evidence 在测试前后只读导出白名单资源集合/数量/余额/关口/审计；不输出
  凭据、自由文本或原始快照。scripts.p9_report 识别未运行/失败/跳过及显式重跑。
- 新增真实回环盘点超时代理和集成用例，不用 MockTransport 证明真实网络故障。
- 补旧 API 单测的显式人员目录替身，保持原认证/状态断言；生产鉴权逻辑未改。
- 新增一个有来源字段断言的真实模型解析样本，原始模型 JSON 与规则融合结果分别核对。
- README、工作台说明、阶段审查、演示说明、Compose 隔离依赖/MCP 叠加、CI 页面入口。

无业务 API 或数据库结构变化，无新增迁移，无历史迁移/计划/签字/执行键/收据/账务/
已发布制度修改。详细阶段与 API 清单见 p9-stage-audit-2026-11-03.md。

## 已结束批次

| 原始证据（tmp/） | 结果 | 解释 |
|---|---|---|
| p9-unit-20261103.log/xml | 532 通过、31 失败 | 旧 API 单元夹具缺人员目录依赖，原记录保留 |
| p9-unit2-20261103.log/xml | 563 通过、605 deselected | 补显式目录替身后的完整非集成测试；不作为真实服务证据 |
| p9-components-20261103.log | 非零退出、未生成完整汇总 | 不记为通过，保留原件 |
| p9-components2-20261103.log | 116 通过，19 文件 | maxWorkers=2 完整重跑；组件 API 使用替身 |
| p9-build-20261103.log | vue-tsc + Vite 通过 | 页面类型与生产构建 |
| p9-opa-20261103.log | 73/73 | 真实 OPA 策略测试 |
| p9-extra-20261103.log/xml | 22 通过、1 失败 | 三档金额/剩余余额/退款/聚合/到期通过，初版盘点代理失败 |
| p9-network-diagnostic-20261103、p9-network2-20261103 | 各 1 失败 | 代理继承系统 HTTP 代理导致全部系统超时，不是期待的单系统故障 |
| p9-network3-20261103.log/xml | 1 通过 | 代理回环 trust_env=False 后 ticket 超时、另三系统完整、资源/收据不变 |
| p9-old-probes-20261103.log/xml | 4 通过 | 原两项及两个组合失败探针原断言 |
| p9-old-ui-probes-20261103.log/xml | 11 通过 | 原 P8 前端探针 |
| p9-delivery-unit-20261103.log/xml | 4 通过 | 清单、缺证据/跳过反例、单次模型调用上限；模型客户端为替身 |
| p9-rag-20261103.log | 非零退出 | Windows GBK 无法打印勾号；未计为通过 |
| p9-rag2-20261103.log/json | 4 例通过 | PYTHONUTF8=1，现行采购制度 recall@5/MRR/top1=1；伪造引文拒绝 |
| p9-guardrails-20261103.log/json | 安全门禁通过 | 纯规则：危险拦截1、误拦0；意图准确率0.767，不能称通用理解全部正确 |
| p9-live-model-20261103.json | 调用成功、融合字段断言通过 | 第一版不足以独立证明原始模型字段正确；保留而不作为最终质量依据 |
| p9-live-model-raw-20261103.json | 1 个原始模型样本通过 | 实际 deepseek-flash；822 输入+28 输出=850 tokens；无业务执行 |

本轮模型共两次真实调用，同一合成样本，每次850 tokens；没有调用付费业务供应商。
只声明入职字段解析的小样本效果，不推断四业务自然语言理解的整体准确率。未知费用未
编造估价，账单为准。新服务集成 DSL 不含模型质量通过率。

## 业务效果证据示例

1. 员工入职申请 28f537e9-dc5e-542f-a161-c5415a6be4e1：账号、邮箱、成员、工单各新增1；
   订单0、余额10000000分不变。前后资源集合和计划摘要在 services 批次 evidence 下。
2. 499999/500000/500001分三档申请分别为 684d77ef-b586-554d-b60c-d5c651470799、
   b98a36f7-f641-5b83-a37c-354d7527feae、ca44b144-e1fc-5a33-81ca-17d60d7ba678。
   各订单1、席位1、purchase分录1；余额9500001/9500000/9499999。高额两关之间订单0。
3. 聚合需求999800分：供应方订单1、席位2、purchase分录1、余额9000200；撤权子申请
   保持blocked且没有第二次付款。tmp/p9-extra-evidence-20261103/795949b505324c23a651.json。
4. 真实盘点超时：tmp/p5-browser/p7-a6a00ff80d/verification.json，收据23→23，业务写0。

完整 ID/资源集合来自合成隔离数据。测试结束删除自有数据库后依证据重放，不把已删除的
测试申请描述为当前可登录的生产数据。

## 截图与边界

本轮已人工查看移动离职 p6-offboarding-success-7d0cab6390/p6-10-observe-emp/page.png
及桌面转岗 p6-transfer-success-c61004edbd/p6-10-observe-other/page.png（均在 tmp/p5-browser）。
离职回收后订阅未知明确 partial_complete，转岗差异完成为 completed。worker 日志中的
mcp_initialized/mcp_tools_listed/mcp_tool_completed 才证明 MCP，ASGI/报价HTTP不算。

MockCorp 与未接入真实供应方、实物/多币种/HRIS等边界见 p9-delivery-usage.md。
Compose 仅配置解析通过；本轮真实服务启动是现有进程验收工具，不声称已完成生产容器部署。
CI 配置已更新，但本机结果不等于远端 GitHub Actions 已执行。

## 最终收尾结果

完整真实服务批次已结束：`tmp/p9-services-20261103/run.log` 报告 **227 passed in
5367.52s，0 failed，0 skipped**，并由 `scripts.verify_integration` 在
`caseflow_verify_*` 隔离数据库中执行 head→base→head 后清理自有数据库。覆盖选择保存在
`tmp/p9-services-20261103/selection.json`，包括 A01/A03/A05、O02–O06、R01–R06、
M01–M06/M08、S01–S06；证据 JSON 保存在同目录 `evidence/`。该批次使用真实隔离
PostgreSQL 15432、Redis 16379、OPA、API、worker、MCP 与 MockCorp；未操作原业务库或
`caseflow-worker-1`。

真实页面批次 `tmp/p9-pages-20261103.xml` 为 **18 passed**，工作台批次
`tmp/p9-workspace-pages-20261103/results.xml` 为 **15 passed、1 failed**：部分采购补正
场景首次获取两行报价时，第二行响应尚未到达，提交按钮在 5 秒断言窗口内不可用。
原截图、HTTP 记录及失败 XML 保留；原代码、原断言独立复验
`tmp/p9-workspace-recheck-20261103.xml` **1 passed in 102.96s**，最终交付与账务断言通过。
未改超时时间，未删失败断言。首轮根因未确证为某一系统瓶颈，保留并发负载时延风险。
非集成回归为 **563 passed, 605 deselected**；Vue 组件为 **116 passed / 19 files**，
生产构建、ruff、格式检查、OPA **73/73** 均通过。盘点超时真实网络故障批次
`tmp/p9-network3-20261103.xml` 为 **1 passed**，确认仅 ticket 超时且资源与收据不变。

首次汇总遗漏两个批次子目录中的 `results.xml`，保留
`tmp/p9-matrix-final-20261103.json`（4/33）作为错误输入的中间报告。补全真实 JUnit
输入后 `tmp/p9-matrix-full-20261103.json` 为 **32/33**，U01 存在上述真实失败。
再加入显式独立复验，`tmp/p9-matrix-verified-20261103.json` 为 **33/33**，覆盖
269 个去重测试节点，0 个最终失败/跳过/未运行。矩阵表见 p9-final-matrix-2026-11-03.md。
模型质量仍只声明 1 个 `deepseek-flash` 入职解析样本；规则护栏和 RAG 结果
分别见 `tmp/p9-guardrails-20261103.json`、`tmp/p9-rag2-20261103.json`，不替代真实模型
通用质量评估。

## 未完成与边界

工作台失败原件保留，独立复验闭环通过；未验证并发压测响应时间 SLA。
真实供应方、HRIS、GitHub/GitLab、
Jira、真实支付、多币种、实物采购及订阅争议退款仍未接入。Compose 文件已提供隔离依赖
与 MCP 叠加配置，但本轮未宣称生产容器部署完成；CI 配置已更新，远端 Actions 尚未执行。
这些边界保持未完成，不能以历史报告或 HTTP 200 替代业务终态证据。

## 精确命令与文件清单

环境为上文隔离 PG/Redis，确定性命令使用 `PLANNING_PROVIDERS=[]`。
服务和工作台批次的完整 pytest 选择、参数及可执行文件在各自 `selection.json`，
对应完整 `run.log`/`results.xml`，不能省略其选择范围后声称全库集成测试通过。

```powershell
uv run python -m scripts.verify_integration tests/p8_browser_acceptance.py::test_real_page_partial_procurement_correction_retains_paid_seat -p scripts.p9_evidence -v --tb=short -rA --junitxml=tmp/p9-workspace-recheck-20261103.xml
uv run python -m scripts.p9_report --collection tmp/p9-matrix-collection2-20261103/collection.json --xml tmp/p9-services-20261103/results.xml tmp/p9-extra-20261103.xml tmp/p9-network3-20261103.xml tmp/p9-pages-20261103.xml tmp/p9-workspace-pages-20261103/results.xml tmp/p9-workspace-recheck-20261103.xml --output tmp/p9-matrix-verified-20261103.json
uv run ruff check .
uv run ruff format --check .
git -c core.whitespace=cr-at-eol diff --check
# 以下在 apps/web
npm run build
npm test -- --maxWorkers=2
```

收尾检查 ruff 通过、457 个 Python 文件格式通过、diff whitespace 通过
（`tmp/p9-closeout-{lint,format,whitespace}-20261103.log`）；Vue 类型/构建通过；
组件重跑 116/116。组件 stages 夹具有三个 Boolean prop 缺省警告，断言通过；没有删断言消音。
初次直接执行 `python scripts/p9_report.py` 缺少模块路径失败，改用上述 `python -m` 入口。
最终工作区清单及 SHA256 为 `tmp/p9-workspace-delivery-20261103.json`，包含相对首轮捕获的变化；
收尾中间指纹 `tmp/p9-workspace-final-20261103.json` 亦保留。
首轮捕获时已有早期 P9 文件，不把该差异误称为全部 P9 增量或干净提交。

交付文件：`docs/design-decisions/0042-p9-acceptance-evidence.md`、ADR 索引、README、
`docs/workspace-usage.md`、`docs/end-to-end-audit.md`、`docs/p9-*.md`；
`eval/scenarios.py`、`eval/suites/p9_services.json`、`eval/suites/p9_model.json`、`eval/p9_model.py`；
`scripts/p9_demo.py`、`scripts/p9_evidence.py`、`scripts/p9_report.py`；
`tests/test_p9_delivery.py`、`tests/test_p9_network_faults_integration.py`、`tests/p9_inventory_fault_server.py`；
`docker-compose.verify.yml`、`docker-compose.mcp.yml`、`.github/workflows/ci.yml`。
旧 API 单测目录替身涉及 `tests/conftest.py`、`test_api_policy_gate.py`、`test_evals_api.py`、
`test_guardrails_api.py`、`test_planning_api.py`、`test_policies_api.py`。无新增业务迁移。

收尾已确认 P9 pytest/verify/只读归档进程退出；本轮创建的验证库由验证器清理。
原隔离依赖容器与原业务 worker 保留，未执行全局进程清理。
