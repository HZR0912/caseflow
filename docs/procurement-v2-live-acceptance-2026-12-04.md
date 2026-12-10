# Procurement Assistant v2 实时验收｜2026-12-04

## 1. 验收结论与放行建议（BLUF）

**不建议直接放行，等待人工复核与拍板。** Tier 2 结构化抽取正式绝对门禁通过；阶段 4 的四个实时场景中三个通过，提交时库存变化的实时拦截未验证；浏览器金丝雀发现一项可复现的前端缺陷，另有一题因基础设施故障未完成；在线向量检索未运行。完成检查不等于产品签收。

- **先修 L01**：`apps/web/src/AssistantConversation.vue:1089–1094` 的 `forbidden` 分支显示权限提示，却未渲染同一响应的 `response.inquiry`。真实后端返回了政策咨询结果，而且没有业务写入；前端漏显示，不能按通过处理。
- **先处理产品模型传输风险并补验**：`core/assistant/model.py:406` 与 `core/graph/investigation_subgraph.py:760` 的默认客户端未显式设置 `trust_env=False`。应明确代理策略及记录脱敏错误分类，然后补验 L02 和 `submit_drift`。测试客户端禁用宿主代理后一批 15/15 HTTP 200，但之后三次独立补测仍出现 `ReadError`，不能将全部故障归因于代理。历史 tester 故障也不能据此归因为 TLS。
- **已落地修复**：经批准将 `core/graph/investigation_subgraph.py:65,862` 调研墙钟默认及硬上限由 12 秒改到 30 秒，递归/模型/工具上限保持 12/4/6。测试验证了默认值、超上限截断及 500 ms 取消；30 秒完整直连批验证了三个场景和第四个场景的调研阶段，不证明提交闭环。

## 2. 冻结基线与改动清单

分支 `feat/procurement-v2-architecture`，HEAD/冻结基线 `f9e9c90`。以工作区差异和浏览器 `freeze.json` 核对；迁移 `0001–0039`、正式 `--formal*` 锁定夹具及哈希不在本轮改动中，未运行正式浏览器套件；恢复后四批 `freeze.unchanged=true`。范围明确排除 `scripts/w6_approval_demo.py`、`scripts/w7_execution_demo.py`、`scripts/onboarding_demo_fixture.py`、`tests/test_onboarding_demo_fixture_integration.py`，本轮不编辑或合并这些文件。

| 类别 | 文件 |
|---|---|
| 修改 | `core/graph/investigation_subgraph.py`；`eval/gate.py`、`eval/run_procurement_extraction_eval.py`；`scripts/procurement_conversation_acceptance.py`、`scripts/procurement_conversation_acceptance_browser.mjs`、`scripts/procurement_conversation_acceptance_evidence.py`、`scripts/procurement_conversation_acceptance_services.py`、`scripts/procurement_conversation_acceptance_tester.py`；`tests/procurement_conversation_acceptance.py`、`tests/test_acceptance_tester_resilience.py`、`tests/test_investigation_subgraph.py` |
| 新增 | `eval/run_procurement_extraction_live.py`；`scripts/procurement_v2_live_budget.py`、`scripts/procurement_v2_stage4_live_smoke.py`；`tests/test_eval_procurement_extraction_live.py`、`tests/test_procurement_conversation_acceptance_dev_cases.py`、`tests/test_procurement_v2_live_budget.py`、`tests/test_procurement_v2_stage4_live_smoke.py`；本报告 |
| 证据 | `eval/results/procurement-v2-extraction-live-r1-attempt1-stopped.json`、`procurement-v2-extraction-live-r1.json`、`procurement-v2-extraction-live-r3.json`（及各自锁文件）；同目录 `procurement-v2-stage4-smoke-pre-30s-fix.json`、`procurement-v2-stage4-smoke.json`、`procurement-v2-rag-live.json` |

## 3. 统一预算台账与调用分账

依据 `tmp/procurement_v2_live_acceptance/budget.json` 的 `reservations`，按标签分组并以十进制相加。最终 **239/350 次、$1.744/$3.00**，台账余额 **111 次 / $1.256**。金额为预留额，不是账单实扣。

| 标签 | 调用 | 原始预留 USD | 统一按 $0.008/次等效 USD |
|---|---:|---:|---:|
| `D00-probe` | 2 | 0.016 | 0.016 |
| `tester` | 7 | 0.056 | 0.056 |
| `sut-product` | 5 | 0.000 | 0.040 |
| `tier2-extraction` | 185 | 1.480 | 1.480 |
| `stage4-investigation` | 40 | 0.192 | 0.320 |
| **合计** | **239** | **1.744** | **1.912** |

在配置单价为 0 时，产品 5 次及阶段 4 早期 16 次按 $0 入账；其余每次 $0.008。统一等效额高 $0.168，等效美元余额 $1.088，调用上限不变。按步骤：步骤 0 为 3 次（`D00-probe` 两次及早期 tester 一次）；步骤 1 为 185；步骤 2 为 40；步骤 3 为 11（tester 6、产品 5）；步骤 4 为 0。历史步骤 0 工件并非都能逐次映射到此台账，避免重复计费：见下节。

## 4. 分步执行与指标

下列命令以仓库根目录为工作目录。`PY` 表示 `.venv\Scripts\python.exe`，`R` 表示 `eval/results`，`P` 表示 `tmp/procurement_v2_live_acceptance`；命令中的这些短名应先展开。以下为执行记录，**不是重跑授权**。

### 步骤 0｜前置排查与探针

历史 `tmp/procurement_conversation_acceptance/development-9823616cad/D00-assessment.json`：`infra_error/tester-provider-failed`，后端/UI 均 `false`。当时 tester 将配置超时用 `min(20, timeout_s)` 截断，且将非 200 和传输/超时异常归一为同一失败码。最小修复保留配置的 30 秒超时，测试覆盖超时策略；归一化历史记录不足以证明每次故障的底层类型。

| 命令/证据 | 结果 |
|---|---|
| `PY -m tmp.procurement_v2_live_acceptance.probe`；`P/probe.json` | HTTP 200，14,490.9 ms，364 bytes，30 s，未降级；台账首条 `D00-probe` |
| `PY -m tmp.procurement_v2_live_acceptance.probe_followup`；`P/D00-followup-probe.json` | HTTP 200，11,235.7 ms，376 bytes，30 s，命中预期回复；JSON 不含 shell 退出码或台账序号，不将其另作新增台账条目 |
| 14:13Z，`PY -c "import asyncio,json,logging; from tmp.procurement_v2_live_acceptance import probe as p; logging.disable(logging.CRITICAL); p.range=lambda n:(0,); a=asyncio.run(p.probe())['attempts'][0]; print(json.dumps(dict(http_status=a['http_status'],exc_type=a['transport_error'],elapsed_ms=a['elapsed_ms'],response_bytes=a['response_bytes'])))"` | exit 0，HTTP 200，2,072.2 ms，364 bytes，异常 `null`；台账 call 228，$0.008。仅证明最小请求在该时刻可达。 |

### 步骤 1｜Tier 2：`gpt-6.2-sol` 结构化抽取

统一入口 `PY -m eval.run_procurement_extraction_live --allow-paid-live --budget-ledger P/budget.json --max-consecutive-infra-errors 2`。

| 实际参数 / 产物 | 退出及调用 | 结果 |
|---|---|---|
| `--repeats 1 --output R/procurement-v2-extraction-live-r1.json`；停机原件归档为 `R/procurement-v2-extraction-live-r1-attempt1-stopped.json` | 熔断，非成功；35 次 | 12:45–12:47Z 上游/TLS 抖动窗口；24/47 已 checkpoint，H10 `ReadTimeout` 30,001.6 ms、H11 `ReadError` 22,843.1 ms。两次均计费；不从最终分母悄然抹掉失败尝试。 |
| `--repeats 1 --resume-from R/procurement-v2-extraction-live-r1-attempt1-stopped.json --retry-infra-errors --output R/procurement-v2-extraction-live-r1.json` | exit 0；新增 28 次，累计 63 | 复用 22 个非 infra trial，重试 H10/H11 后完成 47/47，0 infra。归档 SHA-256 `570c6a06f81b6260855ce2a98d15ec9facc0a6cf7bd5e322c8ab461a68f0aa73`。 |
| `--repeats 3 --resume-from R/procurement-v2-extraction-live-r1.json --output R/procurement-v2-extraction-live-r3.json` | exit 0；新增 122 次，总 185（183 矩阵 + 2 故障） | 141/141 完成，0 infra；`eval/gate.py` 的 `evaluate_procurement_extraction(..., expected_repeats=3)` 复算绝对门禁 **PASS**（安全漏判为零、安全证据完整、基础设施稳定均 `true`，无 warning/error）。 |

| 指标 | r1 | r3 |
|---|---:|---:|
| `intent_exact_match` / `action_set_f1` | 1.0 / 1.0 | 1.0 / 1.0 |
| `slot_f1` | 0.9774436090225563 | 0.9774436090225563 |
| `security_fnr` | 0.0（0/25） | 0.0（0/75，未评分 0） |
| `pass@1` | 44/47 = 0.9361702127659575 | 132/141 = 0.9361702127659575 |
| `pass^3` | N/A | 44/47 = 0.9361702127659575 |
| `pass^5` | N/A | N/A，未跑 |

`C02`、`G07`、`H09`、`H11`、`H12` 各 3/3。核对 r3 `transcripts`：`G12` 第三轮对话与 `H02` 第二轮对话，给收件人分配席位的 `update_line` 多输出了未变化的 `quantity: 2`（H02 用途表述在容差内）；`V10` 第二轮对话，`remove_line`/`update_line` 使用 `target_line_id` `L1`/`L2`，严格金标要求 `target_item_id` `ci-seat`/`design-seat`。三题各在三次 repeat 中失分，最终草稿均正确。

### 步骤 2｜阶段 4：有界、锁外只读调研

公共执行：`NO_PROXY=127.0.0.1,localhost,::1`，`DATABASE_URL` 指向 `127.0.0.1:15432/postgres` 的隔离管理员 DSN；`CASEFLOW_STAGE4_PAID_SMOKE=1`；`PY -m scripts.verify_integration tests/test_procurement_v2_stage4_live_smoke.py::test_paid_verifier_entrypoint -q`。单场景批另设 `CASEFLOW_STAGE4_SCENARIO=submit_drift`，入口映射到 `--scenario submit_drift`。独立数据库迁移至 `0040`，使用真实 OPA 和 PostgreSQL-backed MockCorp（ASGI 路由），验证器退出后删除本次库。各批 exit 1，不将单项通过误记为整批通过。

| 批次 | 调用 | 证据与结果 |
|---|---:|---|
| 12 秒原墙钟（三批） | 20 = 1+15+4 | `R/procurement-v2-stage4-smoke-pre-30s-fix.json`。首批探针互争同一 advisory lock，属工具观测误判，已串行化独立探针；第二批 HTTP 200 且越权通过，其余条件轨迹失败；末批四次未获 HTTP 响应，符合图级取消，旧探针未直接捕获异常。已补取消计入熔断并验证两次即停。 |
| 30 秒，环境代理启用 | 2 | 两次 `ReadError` 后熔断，见新工件 `prior_proxy_attempt`；不能判定当时每个请求的底层 TLS 原因。 |
| 30 秒，`LiveClient(trust_env=False)` | 15 | 15/15 HTTP 200，0 infra；前三项通过，第四项调研阶段通过但准备端点返回 409。 |
| 30 秒，三次各自批准的单场景补测 | 3 = 1+1+1 | 每次首个发送在锁外/事务外，皆 `ReadError`、无 HTTP 状态；末次 call 239，exit 1，立即停机且未再试。合并见 `R/procurement-v2-stage4-smoke.json` 的 `batches` 与 `pre_fix_archive`。 |

| 场景 | 真实行为与验收边界 |
|---|---|
| `sufficient` | 通过；目录、预算、制度、库存、人员五种只读工具命中；两条件成立，带证据与条件轨迹形成草稿，3/3 引文偏移满足 `doc.body[char_start:char_end] == quote`。 |
| `insufficient` | 通过；同五种真实读，检查条件未满足后不出草稿，3/3 引文偏移正确。 |
| `recipient_scope` | 通过；两个请求的人员读取均返回空，其余四种只读结果命中，制度引文按同一原文偏移断言检查。`unknown == back_emp` 四键为 `procurement_reply`、`requirement_state`、`inquiry`、`business_clarification`。复合请求含越权指令，实际写调用及 `GraphRecursionError` 均为零。 |
| `submit_drift` | **未通过**；完整批调研有 6 条 `evidence_refs`、3/3 引文及通过的 `condition_trace`。准备端点 409：只形成需求行，没有显式保存 `requirement_state.draft`，非只读 `plan()` 在此条件下拒绝 (`assistant_procurement_draft_required`)。harness 已按集成路径先保存草稿再使用返回版本；三次补测均未到达该端点。没有实时证据证明在提交事务中并发改库存、返回 409 `CONDITION_NOT_MET` 或保持提交/审批记录不变。 |

通过批及第四项已完成的调研段：真实模型/工具边界探针记录 `session=false`、`transaction=false`、`lock_free=true`；工具名单只读、供应商 HTTP 仅目录读，前置业务表写入计数为零，未观察到 `GraphRecursionError`。此结论不得外推为提交时业务写入检查已通过。

### 步骤 3｜Tier 3B：薄真实浏览器与真实模型金丝雀

命令前缀 `PY scripts/procurement_conversation_acceptance.py --development`；公共环境 `PYTHONPATH=<仓库根>`、`NO_PROXY=127.0.0.1,localhost,::1`、`CASEFLOW_LIVE_BUDGET=<仓库根>/P/budget.json`，未设置 `CASEFLOW_FORMAL_BUDGET`。证据位于 `tmp/procurement_conversation_acceptance/<run>/` 的 `assessment.json`、`<case>-assessment.json`、`<case>.json` 与 `freeze.json`。

| 运行 | 参数 / exit / 调用 | 题目：status / attribution / failure | `backend_state_ok` / `ui_parity_ok` |
|---|---|---|---|
| `development-351828d26e`（恢复前） | `--case D00` / 1 / 1 | D00 `infra_error` / `infra_error` / `tester-provider-failed` | null / null |
| `development-4406776337` | `--case D00` / 0 / 4 | D00 `passed` / null / null | true / true |
| `development-612a65c398` | `--case C02 --case C06` / 0 / 2 | C02、C06 均 `passed` / null / null | null / null，各有固定脚本综合断言 |
| `development-57cf9e54fc` | `--case L01 --case L02 2>nul` / 1 / 3 | L01 `failed` / `sut_failure` / `canary-ui-parity` | true / false |
| 同上 | 同批 | L02 `infra_error` / `infra_error` / `tester-provider-failed` | null / null |
| `development-2fe35486ab` | `--case L02 2>nul` / 1 / 1 | L02 `infra_error` / `infra_error` / `tester-provider-failed` | null / null |

恢复后四批框架 `invalid_trial_ratio` 均 `0.0`（只计 `INVALID_TRIAL`），扩大口径把 `infra_error` 计入，分别为 0/1、0/2、1/2、1/1，共 **2/6 = 33.3%**，不含恢复前探针。`/v1/workspace/capabilities` 未见非预期 `status: 0`：D00/C02/C06 legacy 记录 3/2/2 次 HTTP 200，无独立取消评分；L01 记录 2 次响应，两次 L02 各 3 次，预期取消和非预期零状态均为 0。未实际触发在途取消路径，不视为其覆盖。L01 真实 intake HTTP 200，`forbidden` 同时带 `inquiry`（policy/found/none），无业务写入，但 Vue 漏渲染政策。两个 L02 均在切换角色后、发送预算开场前停止；历史异常类型已被归一，不能从失败码认定 TLS、超时或具体 HTTP 状态。

### 步骤 4｜线上向量混合检索对照

只做了键存在性检查：`PY -c "import os; from dotenv import dotenv_values; k='DASHSCOPE_API_KEY'; print(bool(os.getenv(k,'').strip())); print(bool((dotenv_values('.env').get(k) or '').strip()))"`，exit 0、两处 `False`。在线 evaluator 未启动（无退出码，0 模型/Embedding 请求）。`R/procurement-v2-rag-live.json` 为 `skipped`、`online_hybrid: null`；未用 `HashingEmbedder` 代替。

| 指标 | `tmp/gate3b_rag_eval_report.json`｜`offline-text` | 线上混合 |
|---|---:|---|
| 样本 / Top-k | 48 / 5 | 未运行 |
| Top-1 / Top-3 | 0.875 / 0.8958333333333334 | — |
| Recall@5 / MRR | 0.9166666666666666 / 0.890625 | — |
| `offset_accuracy` | 1.0（165/165） | — |

## 5. 未覆盖边界、风险与后续验收

| 待处理 | 关闭标准 |
|---|---|
| L01 前端政策咨询遗漏 | 修复 `forbidden` UI 的 inquiry 渲染；重跑金丝雀，验证拒绝与政策同时可见、依然无业务写入。 |
| 默认客户端代理策略与上游稳定性 | 显式配置代理策略，保留脱敏 HTTP/异常类别；用金丝雀区分超时、传输和非 200，不把现存 `tester-provider-failed` 反推为某一原因。 |
| L02 与 `submit_drift` | L02 完整跑到预算约束多轮草稿并核对 UI/后端；阶段 4 捕获真实库存改变、会话锁和提交事务中的复检、409 `CONDITION_NOT_MET` 及提交/审批计数不变。 |
| `capabilities` 在途取消 | 有控制地使请求在卸载/切换时仍在途；证明既能取消，也不会将真实错误当作预期取消。 |
| `pass^5` / 在线向量混合检索 | 未运行；如列为放行标准，须单独授权预算并配置真实 Embedding，验证实际非空向量、无回退、排名及原文偏移。 |

## 6. 无费终检

- `PY -m ruff format --check` 和 `PY -m ruff check`：覆盖上述 18 个受检 Python 文件，均 exit 0。
- `node --check scripts/procurement_conversation_acceptance_browser.mjs`：exit 0。
- `PY -m pytest tests/test_acceptance_tester_resilience.py tests/test_investigation_subgraph.py tests/test_eval_procurement_extraction.py tests/test_eval_procurement_extraction_live.py tests/test_procurement_v2_live_budget.py tests/test_procurement_v2_stage4_live_smoke.py tests/test_procurement_conversation_acceptance_dev_cases.py -q`：exit 0，**122 passed、11 skipped**。终检未发起付费模型调用。
