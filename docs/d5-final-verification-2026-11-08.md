# D5 最终真实模型验收

日期：2026-11-08（Asia/Shanghai）。结论：**D5 通过**。最后查询顺序修复后的最终 API 有 HR / 无 HR、普通入职模型页面、高额附带采购模型页面四个必需场景，已在同一冻结源码和配置上全部重新执行并通过。已停止额外收费调用。具备进入 D6“离职、转岗与临时授权助手”的条件，本次未启动 D6。

## 用户问题与可用流程

本次续办只补最终真实模型证据并落实追加预算。自然语言目标由真实 `deepseek / deepseek-flash` 查询可信人员、岗位模板及采购目录/许可，受校验的 `prepare_onboarding` 结果进入页面人员/商品选择、加密草稿、不可变 proposal 和原 P5 preview，再由测试用户明确确认，经原审批和 worker 执行。无 HR 分支只查询并等待确认，不生成可执行方案。

最终四个节点为：

```text
tests/d5_model_smoke.py::test_real_onboarding_hr_observation_branch[True]
tests/d5_model_smoke.py::test_real_onboarding_hr_observation_branch[False]
tests/d5_model_browser.py::test_model_driven_onboarding_browser[normal]
tests/d5_model_browser.py::test_model_driven_onboarding_browser[high_purchase]
```

## 修改与契约

本次仅改 `scripts/d5_budget.py`、`scripts/d5_model_smoke.py`、`tests/test_d5_budget.py`。D5 常量、smoke 预检、ASGI 测试配置和真实 HTTP API 子进程均使用累计 USD 0.30；单轮 USD 0.06。新增显式 `--apply-approved-budget-increase`，在原台账同一锁内把 USD 0.12 原子升级为 USD 0.30，追加授权时间、原始 SHA、调用数和预留额；fsync、临时文件 replace、并发保护及旧配置拒绝保持。遗留导入仍先记原 USD 0.12，追加授权独立留痕。每次调用记录进程实际采用的 cap 和 round，新增 11 条均核对为 0.30 / 0.06。

没有新增 D5 功能或修改审批/业务边界，没有修改共享模型适配器、Decision schema、观察协议、采购执行、历史迁移、策略或旧 P8 探针。原应用限制仍为每轮 3 次模型、6 次工具、900 输出 token；模型 HTTP 超时上限仍为 12 秒。高额场景完整观察及查询指南进入原 `reservation(context)` 计算，三次预留合计 USD 0.01694910，没有忽略观察输入或放宽调用限制。

## 冻结基线

HEAD：`8c1339d1a0f7e08d51340d28680e9dde09d3411a`。仅记录 HEAD 不足以复现工作区，完整清单覆盖未跟踪的实现、测试及非敏感配置：

- 源码清单 SHA256：`7dbb5f8f14d9680a008663aaf9a0d4e2f22eb753fde41ddc9af30839f76d449c`。
- 工作区 tracked diff SHA256：`d812ef720defdcb141721c1b69b64222783fc84eda388f3c61451690e48e13ad`。
- 有效模型/预算配置 SHA256：`9ee239fb180e1f61d55426f992ba58d3c9d5ee3612c69a85c6af3f56cd860eef`。
- 本地配置文件只保存 SHA256：`0c0c05875760f251c567654b854b4507f8e929f37880d680da0c36d39884717e`，不保存配置密钥或 endpoint 明文。

见 `tmp/d5-final-20261108/final-baseline.json`。两个最终真实模型命令的执行前完整基线、配置 SHA 和执行后源码 SHA 均一致，期间无业务或协议修复。相较上次最终清单只变化上述三个预算文件。`command-index.json` 保存每条实际命令、时间、退出码、日志 SHA、执行前后指纹。两组真实模型是本次最终四场景，未使用 r2 API 或旧普通页面替代。

## 验收矩阵

| 要求 | 对应实现 | 测试 | 证据 | 结果 |
|---|---|---|---|---|
| 可信 HR、岗位、资源、同名/映射/范围隔离 | `core/assistant/queries.py`、`core/assistant/onboarding_options.py`、`core/graph/onboarding_p5.py` | `tests/test_d5_onboarding_integration.py`、`tests/test_p5_hr_concurrency_integration.py`、`tests/d5_model_smoke.py` | `tmp/d5-final-20261108/d5-deterministic.log`、`tmp/d5-20261108/p5-p6-d3-full.log` | 通过 |
| 对话日期/期限/岗位资源/采购修改，上海时区及旧确认失效 | `core/assistant/onboarding_options.py`、`apps/web/src/OnboardingAssistant.vue`、`core/assistant/service.py` | `tests/test_d5_goal.py`、`tests/test_d5_recovery_integration.py`、`tests/test_d2_assistant_integration.py`、`tests/d5_browser_acceptance.py` | `tmp/d5-final-20261108/python-unit.log`、`tmp/d5-final-20261108/d5-deterministic.log` | 通过 |
| 普通/高危/未来/附带高额采购，确认、独立审批、worker与账务 | `core/assistant/adapters.py`、`core/graph/onboarding_p5.py`、`core/procurement/intake.py` | `tests/d5_browser_acceptance.py`、`tests/test_d5_onboarding_integration.py`、`tests/test_p6_expiry_integration.py` | `tmp/d5-20261108/d5-browser-closeout.log` | 通过 |
| 同部门单人会话批次，原整单审批、防拆单、审计回滚、部分进度及逐人席位 | `core/assistant/onboarding_batches.py`、`core/procurement/delivery.py` | `tests/test_d5_onboarding_integration.py`、`tests/test_d5_recovery_integration.py`、`tests/d5_browser_acceptance.py` | `tmp/d5-final-20261108/d5-deterministic.log`、`tmp/p5-browser/p7-82c853de9b/verification.json` | 通过 |
| 已付/建号补正、未知结果原键查证、保留资源收据余额流水 | `core/graph/onboarding_continuation.py`、`core/tools/preview_auth.py` | `tests/test_d5_recovery_integration.py`、`tests/test_p8_paid_continuation_integration.py`、`docs/review_probes/test_p8_paid_continuation_20261103.py` | `tmp/d5-final-20261108/paid-probe.log`、`tmp/d5-20261108/d2-d3-d4-p7-p8-full.log` | 通过 |
| 真实模型 API 有 HR / 无 HR，两分支 schema、来源引用和零业务写入 | `core/assistant/runs.py`、`core/assistant/reasoning.py` | `tests/d5_model_smoke.py` | `tmp/d5-final-20261108/model-api-final.log`、`tmp/d5-final-20261108/model-evidence-summary.json` | 通过 |
| 真实模型浏览器普通及高额采购，模型到方案真实关联 | `apps/web/src/AssistantConversation.vue`、`apps/web/src/OnboardingAssistant.vue` | `apps/web/tests/d5-onboarding.test.ts`、`tests/d5_model_browser.py` | `tmp/d5-final-20261108/model-browser-final.log`、`tmp/p5-browser/p7-680a8e847e/verification.json`、`tmp/p5-browser/p7-2086a1143a/verification.json` | 通过 |
| 统一历史预算、调用前预留、原子并发、重启续算与失败保留 | `scripts/d5_budget.py`、`scripts/model_smoke_budget.py` | `tests/test_d5_budget.py`、`tests/test_d4_budget.py`、`tests/test_d3_smoke_budget.py` | `tmp/d5-final-20261108/budget-unit.log`、`tmp/d5-final-20261108/budget-reconciliation.json` | 通过 |
| 不同创建键同时竞争同一批次，冲突方无重复子会话或业务写入 | `core/assistant/onboarding_batches.py` | `tests/test_d5_onboarding_integration.py::test_batch_different_creation_keys_conflict_concurrently` | `tmp/d5-final-20261108/d5-deterministic.log` | 通过 |

## 复现、失败与复验

历史报告 `docs/d5-verification-2026-11-08.md` 及其 selections 完整保留，没有将旧失败改为成功。此前 API r1 的 people.query=`HR` 导致漏查，增加查询语义指南后 r2 通过；旧高额页面第一次 `assistant_fact_source_missing`，第二次在第三回合继续 licenses 查询触发 `assistant_model_call_limit`。最终指南要求先批量 people/catalog，再批量 templates/必要 licenses，第三回合输出候选。本次在这份最终指南上四场景全部重新执行。

本次预算迁移先用两个新增测试复现尚无迁移入口（2 failed），完成最小实现后预算相关完整组 23 passed；全非 integration 单元 685 passed。该复现未进行收费请求。本次真实模型四场景第一次完整运行均通过，没有新增模型失败或收费重试。历史全部模型 case、失败诊断及调用 6–34 的 attempt 记录仍可查；最早 5 次及其 USD 0.01790100 原导入预留保持，早期日志另存原 2026-11-06 目录。

### B 类：真实模型 API

API 整文件 2/2 通过。两者均 `mode=model`、`completed`、`finish_reason=stop`、schema `validated`、usage known；有 HR 实际查询 people/templates 并引用 `e1.0/e2.0`，产生 `prepare_onboarding`；无 HR 实际查询 people 后提出 missing_evidence 问题、candidate 为空。前后供应方业务快照完全相同，未创建账号、权限、订单或付款。

| 场景 | 模型 / 工具次数 | 输入 / 输出 tokens | 预留 USD | usage 费率估算 USD | 结果与原始证据 |
|---|---|---|---|---|---|
| api-hr-False | 2 / 1 | 5856 / 40 | 0.00960900 | 0.00180480 | 通过；`tmp/d5-final-20261108/model-api-final/api-hr-False.json` |
| api-hr-True | 3 / 2 | 9342 / 167 | 0.01489350 | 0.00300300 | 通过；`tmp/d5-final-20261108/model-api-final/api-hr-True.json` |
| normal | 3 / 2 | 9357 / 162 | 0.01490430 | 0.00300150 | 通过；`tmp/p5-browser/p7-680a8e847e/verification.json` |
| high_purchase | 3 / 5 | 11446 / 293 | 0.01694910 | 0.00378540 | 通过；`tmp/p5-browser/p7-2086a1143a/verification.json` |

逐次 finish_reason、schema、query、evidence refs、facts、候选、usage、attempt 编号和剩余额度见 `tmp/d5-final-20261108/model-evidence-summary.json`，同样嵌入最终 selections。调用次序中的 API 与浏览器并发预留按原锁累计，case 的预留和费率估算分别与对应 attempt 求和完全一致。

### C 类：真实模型浏览器业务

普通入职证据：`tmp/p5-browser/p7-680a8e847e/verification.json`。真实模型三次调用、两次工具查询后的人员和模板依据进入 `draft.model_source`，`turn_key`、source_version 和 candidate evidence 与原 run 一致。`model_to_form.fields_overwritten_by_test=[]`，测试没有在模型后手填人员、商品或用途。通过原 proposal、P5 preview、具体版本确认、审批和 worker，账号、邮箱、仓库授权、工单各新增一个，4 条原收据逐步核验，ledger/余额未变。刷新后申请关联与重复 worker 防护均通过。

高额采购证据：`tmp/p5-browser/p7-2086a1143a/verification.json`。真实模型在三次调用内完成 people、catalog、templates 和两个 licenses 查询，共 5 次工具；候选引用 `e1.0/e3.0/e2.4/e2.0`。模型识别的 emp、sandbox-seat、ci-seat 进入同一 proposal。数量各 1，真实供应方报价合计 505400 分，未拆分为低额申请。

建议后、方案预演后确认前、提交后尚未审批的业务快照均与初始完全一致。经理完成 foundation 和 procurement 审批后，在 finance 尚未批准时实际再次运行 worker：订单 0、席位 0、余额仍 10000000 分。此时按既有 P5/P7 关口，账号、邮箱、仓库成员和工单已经合法完成；本次没有擅自要求这些前置入职动作等待财务，也未改变契约。独立 finance 身份批准后新增两笔订单和两个逐人席位，seat.user_id 均为本次 emp 的账号，交付 person_id 均为 emp。最终余额与 ledger 均为 9494600 分，三条 ledger 记录（含期初）及 8 条步骤收据一致，再运行 worker 无重复效果。

两目录分别有 10 / 14 张桌面与移动截图、每步脱敏 `network-and-result.json`、审批轨迹、API/worker/供应方日志、确认前后快照。高额最终页面为 `d5-06-result/desktop.png`；方案只声明原入职预演已完成，同时说明附带采购沿用原报价、整单金额与批准链，未宣称尚未执行的采购预演通过。

## 页面、协议与真实/替身边界

A 类确定性证据：本次完整 D5 后端/恢复组 15/15、原 P8 已付补正失败探针 2/2、非 integration 单元 685/685、前端 156/156、vue-tsc + Vite build 通过。最后代码上的旧结构化真实页面五场景 5/5 保持适用，相关业务及 UI hash 未变；普通、高危、未来、高额、HR 修改/批次覆盖见旧 `d5-browser-closeout`。ScriptedModel、structured 卡片及服务端规则日期解释全部只算 A 类。

B 类 API 通过 ASGI 路由访问真实模型 HTTP 服务、隔离 PostgreSQL、真实 OPA 和供应方业务存储；它不等同于网络 HTTP 页面或模型 MCP 测试。C 类为真实 Edge 页面、独立本地 HTTP API、PostgreSQL、OPA、worker 和 MockCorp，业务响应没有拦截或替换。只有 worker 日志中实际 `mcp_initialized` / `mcp_tools_listed` / `mcp_tool_completed` 才计执行 MCP；普通 4 个、高额 8 个完成事件与收据相符。模型供应商调用本身是 HTTP，不冒称 MCP。

所有本次 integration 命令均经 `scripts.verify_integration` 创建本批独立库，head→base→head 后运行，日志均记录只移除该独立库。迁移 head 保持 `0034_onboarding_batches`，未降级演示或业务库。

## 兼容与可重复场景

本次只改预算文件，未改变旧业务路径。`retained-deterministic-evidence.json` 列出旧命令、退出码、日志 SHA 及与当前清单的逐文件差异；`tmp/d5-20261108/shared-compatibility-final.json` 记录共享模型、schema、观察、采购、迁移和策略不变，runs.py 的旧增量仅为 onboarding 查询指南。原完整 D2/D3/D4/P7/P8 组 106 passed、P5/P6/D3 组 95 passed、真实 OPA 73/73 的适用范围仍成立。最终四个模型场景全部为本次新执行，没有引用历史成功样本充数。

各组覆盖重叠，以上数字不累加为唯一用例数。全仓库 Ruff 本次仍为同一未改历史探针 `docs/review_probes/test_d3_evidence_review_20261106.py` 的 12 个问题，format 也仅该文件失败；本次三文件 Ruff/format 全通过。OPA fmt 的未改 `tests/policies/procurement_test.rego` 历史 diff 保留。前端测试有历史夹具 Vue warning，测试和类型构建均通过，未扩大清理范围。

## 实际命令与退出码

以下为实际子命令；统一证据包装器为 `.venv/Scripts/python.exe tmp/d5-final-20261108/run.py <label> <参数>`，包装器保存前后指纹和原始输出。模型页面使用用户已持续批准的 `CASEFLOW_D5_SMOKE_APPROVED=yes`，批准不是新增额度或新台账。

| 批次 | 实际命令 | 退出码 | 日志 |
|---|---|---|---|
| budget-cap-reproduction | `"D:\AI item\caseflow\.venv\Scripts\python.exe" -m pytest tests/test_d5_budget.py -k cap_increase -q --tb=short` | 1 | `tmp/d5-final-20261108/budget-cap-reproduction.log` |
| budget-increase | `"D:\AI item\caseflow\.venv\Scripts\python.exe" -m scripts.d5_model_smoke --apply-approved-budget-increase` | 0 | `tmp/d5-final-20261108/budget-increase.log` |
| budget-unit | `"D:\AI item\caseflow\.venv\Scripts\python.exe" -m pytest tests/test_d5_budget.py tests/test_d4_budget.py tests/test_d3_smoke_budget.py -q --tb=short` | 0 | `tmp/d5-final-20261108/budget-unit.log` |
| changed-format | `"D:\AI item\caseflow\.venv\Scripts\python.exe" -m ruff format --check scripts/d5_budget.py scripts/d5_model_smoke.py tests/test_d5_budget.py` | 0 | `tmp/d5-final-20261108/changed-format.log` |
| changed-ruff | `"D:\AI item\caseflow\.venv\Scripts\python.exe" -m ruff check scripts/d5_budget.py scripts/d5_model_smoke.py tests/test_d5_budget.py` | 0 | `tmp/d5-final-20261108/changed-ruff.log` |
| d5-deterministic | `"D:\AI item\caseflow\.venv\Scripts\python.exe" -m scripts.verify_integration tests/test_d5_onboarding_integration.py tests/test_d5_recovery_integration.py -v --tb=short` | 0 | `tmp/d5-final-20261108/d5-deterministic.log` |
| frontend-build | `npm.cmd --prefix apps/web run build` | 0 | `tmp/d5-final-20261108/frontend-build.log` |
| frontend-tests | `npm.cmd --prefix apps/web test` | 0 | `tmp/d5-final-20261108/frontend-tests.log` |
| model-api-final | `"D:\AI item\caseflow\.venv\Scripts\python.exe" -m scripts.d5_model_smoke --approved` | 0 | `tmp/d5-final-20261108/model-api-final.log` |
| model-browser-final | `"D:\AI item\caseflow\.venv\Scripts\python.exe" -m scripts.verify_integration tests/d5_model_browser.py -v -s --tb=short` | 0 | `tmp/d5-final-20261108/model-browser-final.log` |
| paid-probe | `"D:\AI item\caseflow\.venv\Scripts\python.exe" -m scripts.verify_integration -p tests.conftest docs/review_probes/test_p8_paid_continuation_20261103.py -v --tb=short` | 0 | `tmp/d5-final-20261108/paid-probe.log` |
| python-compile | `"D:\AI item\caseflow\.venv\Scripts\python.exe" -m compileall -q scripts/d5_budget.py scripts/d5_model_smoke.py tests/test_d5_budget.py` | 0 | `tmp/d5-final-20261108/python-compile.log` |
| python-unit | `"D:\AI item\caseflow\.venv\Scripts\python.exe" -m pytest -m "not integration" -q --tb=short` | 0 | `tmp/d5-final-20261108/python-unit.log` |
| repo-format | `"D:\AI item\caseflow\.venv\Scripts\python.exe" -m ruff format --check .` | 1 | `tmp/d5-final-20261108/repo-format.log` |
| repo-ruff | `"D:\AI item\caseflow\.venv\Scripts\python.exe" -m ruff check .` | 1 | `tmp/d5-final-20261108/repo-ruff.log` |

## 原预算台账与追加记录

固定原台账：`tmp/d5-20261106-153455/model-call-budget.json`；ID `d5-cumulative-fee-capped-20261106`。上限变更记录保留原 SHA `a30b59d3fe5df8cf90d25b06dbc8f06da84908fe5c8eb674ce6d8b14608dbb19`，升级前 23 calls、USD 0.10801980 及所有 reservations 原样保留。追加 USD 0.18 后预留余额 USD 0.19198020。本次 11 calls，新增预留 USD 0.05635590；最终累计 **34 calls / USD 0.16437570**，剩余 **USD 0.13562430**，没有释放失败预留或借用其他阶段预算。

本次 usage 按现有 input 0.3 / output 1.2 USD per million 估算 USD 0.01159470，含历史已知估算累计 USD 0.03558960。实际供应商账单不可直接核实，未将估算当实付、未用估算释放保守预留。最终台账 SHA 为 `d1295be4e1d9c980ac7365995c26693d16c7f9a74fc74b23467c4cbf95d04d86`。见 `budget-before.json`、`budget-after-increase.json`、`budget-final.json`、`budget-reconciliation.json` 及原 `.attempts/call-00006.json` 至 `call-00034.json`。

## 未完成项与下一阶段依赖

D5 必需验收无剩余缺口。高危、未来生效、HR 修改、批次部分进度等完整确定性覆盖继续有效，本次没有将它们扩大声称为真实模型页面覆盖。实际供应商结算账单未验证；D6–D10 功能及 D9 广泛模型评测均未执行。历史无关静态问题不属于本次 D5 代码变更。

最终 selections：`docs/d5-final-verification-selections-2026-11-08.json`。原始证据及索引：`tmp/d5-final-20261108/evidence-index.json`；浏览器原件仍在上述两个 `tmp/p5-browser/` 目录，索引逐文件记录 SHA。AGENTS.md 更新 D5 当前状态并保留旧结论为历史。下一项为 **D6“离职、转岗与临时授权助手”**，本次未开始。
