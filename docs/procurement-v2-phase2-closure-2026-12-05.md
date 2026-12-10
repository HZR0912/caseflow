# Procurement V2 二期闭环与扩展验收（2026-12-05）

**不建议直接放行封板（需修复后人工复核）。** F1 线上混合检索、F2 Stage 4 均通过；F3 只确认 L01 修复，L02 仍失败。Tier 2 五轮数据齐全但稳定性门禁未过。扩展浏览器四题中，L05 业务断言通过但 launcher 失败，L04 业务失败，L03/L06 未发出业务输入。离线检查通过不改变这些实测结论。

## 1. 冻结基线与交付范围

分支 `feat/procurement-v2-architecture`，HEAD/冻结基线 `f9e9c90`。一期报告 [procurement-v2-live-acceptance-2026-12-04.md](procurement-v2-live-acceptance-2026-12-04.md) 原样保留。以下是二期及扩展涉及的累计工作树文件；部分文件由一期引入，二期沿用或继续修改，并非本阶段从零新增：

| 范围 | 文件 |
|---|---|
| 前端 | `apps/web/src/AssistantConversation.vue`、`apps/web/tests/assistant-unified-entry.test.ts`、`apps/web/tests/capabilities-abort.test.ts` |
| 调研与传输 | `core/assistant/model.py`、`core/graph/investigation_subgraph.py`、`core/rag/embedder.py`、`tests/test_investigation_subgraph.py`、`tests/test_live_transport_policy.py` |
| 浏览器开发验收 | `scripts/procurement_conversation_acceptance.py`、`scripts/procurement_conversation_acceptance_browser.mjs`、`scripts/procurement_conversation_acceptance_evidence.py`（开发侧辅助脚本，并非产品 `evidence.py`）、`scripts/procurement_conversation_acceptance_services.py`、`scripts/procurement_conversation_acceptance_tester.py`、`tests/procurement_conversation_acceptance.py`、`tests/test_acceptance_tester_resilience.py`、`tests/test_procurement_conversation_acceptance_dev_cases.py` |
| 预算、Stage 4、RAG | `scripts/procurement_v2_live_budget.py`、`scripts/procurement_v2_stage4_live_smoke.py`、`scripts/procurement_phase2_rag.py`，对应 `tests/test_procurement_v2_live_budget.py`、`tests/test_procurement_v2_stage4_live_smoke.py`、`tests/test_phase2_rag_live.py` |
| Tier 2 | `eval/gate.py`、`eval/run_procurement_extraction_eval.py`、`eval/run_procurement_extraction_live.py`、`tests/test_eval_procurement_extraction_live.py` |
| 二期结果 | `eval/results/procurement-v2-phase2-rag-live.json`、`eval/results/procurement-v2-phase2-rag-live-attempt1-failed.json`、`eval/results/procurement-v2-stage4-smoke.json`、`eval/results/procurement-v2-stage4-smoke-pre-phase2.json`、`eval/results/procurement-v2-extraction-live-r5.json`；浏览器产物和台账见下文；本报告 |

排除四个预存脏文件：`scripts/w6_approval_demo.py`、`scripts/w7_execution_demo.py`、`scripts/onboarding_demo_fixture.py`、`tests/test_onboarding_demo_fixture_integration.py`。未改迁移 `0001–0040`、产品 `evidence.py` 或 sealed 文件，未启动 `--formal*` 验收；末尾列出的 formal 文件是本地单测，不是线上正式运行。

## 2. 双台账与 Embedding

金额是保守预留，不是供应商结算。扩展账仅绑定获准的规范化绝对路径，原子扣账，每次至少预留 $0.008，较高估价向上取整。

| 台账 | 分阶段增量（次数 / USD） | 最终 / 上限 | 剩余 |
|---|---|---|---|
| `tmp/procurement_v2_live_acceptance/budget.json` | 一期 239 / $1.744；F2 +3 / $0.024；F3 首轮 ReadError +2 / $0.016；F3 复验 L01/L02 +6 / $0.024 | 250/350；$1.808/$3.00 | 100；$1.192 |
| `tmp/procurement_v2_live_acceptance/budget_phase2_ext.json` | Tier 2 r5 +124 / $0.992；L03–L06 +8 / $0.064 | 132/220；$1.056/$2.00 | 88；$0.944 |

最终 SHA-256：原账 `208184e8d026d9699df8c7666a42f25b95f8544766368a135c49805462af0fdf`；扩展账 `14564197f3fbc5aee9a8c0cc6f16a86c4a7bb8e7528691c8b22d6689d0cd8512`。F1 百炼独立计量：首轮 3 次（独立探针 1 次、隔离评测 2 次）＋修复后 69 次（含探针）＝ **72/85** 次 Embedding，F1 零 GPT，Embedding 结算金额未知。

## 3. F1：百炼线上混合检索通过

首轮探针 HTTP 200，但导入批次失败，verifier exit 1。失败件 `eval/results/procurement-v2-phase2-rag-live-attempt1-failed.json` 保留固定脱敏原因 `embedding-request-failed`；当时 JSON 未保存失败 HTTP 状态。代码定位：原 `MeteredEmbedder` 不是 `DashScopeEmbedder` 子类型，`PolicyStore` 类型检查跳过每批 10 条的裁剪。修复后保留该类型契约，超批发送前拒绝，并记录脱敏 HTTP 状态；未用哈希向量替代。

修复后单次验收 verifier 和评测 CLI 均 exit 0，隔离库删除。探针 HTTP 200、250 ms、1024 维有限非零向量；69 次请求无失败。`eval/results/procurement-v2-phase2-rag-live.json`：48/48 `hybrid`，`failed_routes={}`，当批 112/112 分块向量非空，167/167 引用偏移准确（`offset_accuracy=1.0`）。对照 `tmp/gate3b_rag_eval_report.json` 的 `offline-text`，未拿 degraded 模式代替：

| 指标 | 在线 hybrid | 离线 text |
|---|---:|---:|
| Top-1 | 0.8541666666666666 | 0.875 |
| Top-3 | 0.9166666666666666 | 0.8958333333333334 |
| Recall@5 | 0.9166666666666666 | 0.9166666666666666 |
| MRR | 0.8819444444444445 | 0.890625 |

线上 Top-3 提升，Recall@5 持平，Top-1 和 MRR 下降。此处通过的是线上路径、完整性和引用校验，不代表排序全面优于离线基线。

## 4. F2：Stage 4 `submit_drift` 闭环通过

`eval/results/procurement-v2-stage4-smoke.json` 合计 4/4：`sufficient`、`insufficient`、`recipient_scope` 沿用历史通过记录，二期只实测 `submit_drift`。`eval/results/procurement-v2-stage4-smoke-pre-phase2.json` 为原字节归档（SHA-256 `605b1972c9e02ec5c3e2a1a7408f826bd7a42971f5c914d0bd779876e030f577`）；既有批次均保留。新批 `30s-direct-submit-drift-4` verifier exit 0，3 次模型请求 HTTP 200、0 infra。真实隔离 PG、随机端口 OPA、PG-backed MockCorp：调研模型和读工具均在锁外、事务外运行，取得 6 份证据，校验 3 个引用偏移；保存 draft 后 prepare HTTP 200/`ready`，独立连接使库存 3→1，submit 在会话锁与 `INTRANS` 内复检，返回 409 `assistant_procurement_condition_not_met`。dry-run `plan.preview` +1，提交、审批、非 dry-run 供应商操作、收据、台账与采购操作均 0→0，proposal 与 confirmation 各 1→1；除故意调整的库存外供应商状态未变。隔离库已删除。

## 5. 扩展 1：Tier 2 五轮完整，正式门禁失败

`eval/results/procurement-v2-extraction-live-r5.json`：47×5=235 个唯一试次，无漏无重；r1–r3 的 141 个 trial 和 transcript 与 `eval/results/procurement-v2-extraction-live-r3.json` 逐项一致，r3 SHA-256 `c6b1f2a7949d17e8631d64c033a365be965abfbdc5fc5d45f463d6ae3e321780`。首进程工具超时 exit 124，保留 221/235，非 infra 熔断；正式授权后仅续跑缺失的 14 个试次，未重跑已记录的 infra，续跑 exit 1、`status=complete`、`stop_reason=null`。独立调用 `eval.gate.evaluate_procurement_extraction(..., expected_repeats=5)` 返回 `passed=false`、`mode=absolute`、`errors=["EVAL_INFRA_UNSTABLE"]`；唯一未过检查为 `infra_stable`（V14 r4 原有单次 infra）。

| 指标 | 精确结果 |
|---|---:|
| intent_exact_match / action_set_f1 | 1.0 / 1.0 |
| slot_f1 | 0.9774436090225563 |
| security_fnr | 0.0（0/125，未评分安全试次 0） |
| pass@1 / pass^3 | 各 44/47（0.9361702127659575） |
| pass^5（五轮均通过） | 43/47（0.9148936170212766） |
| infra_error / 可评分 | 1 / 234 |

核心题 C02、G07、H09、H11、H12 均 5/5。全部失分：G12 和 H02 各 r1–r5 槽位 F1 `0.9090909090909091`；V10 r1–r5 槽位 F1 `0.7142857142857143`。这三题的失分均为槽位匹配，意图、动作及安全断言未失分；不应把评分差异解释成已证实的提交故障。V14 r4 是 `infra`，既有该次记录未替换，其他轮通过。

## 6. F3 与扩展 2：浏览器实测

每行目录均在 `tmp/procurement_conversation_acceptance/` 下，证据包括 `<case>.json`、`<case>-assessment.json`、`assessment.json`、`freeze.json`，扩展题另有 `<case>-dev-N.json`。`B/UI` 为 backend state / UI parity；`—` 表示未评分。次数为产物中此轮的 assessment attempt；不是额外手动复跑授权。

| 题 / 阶段 | 目录 | Launcher exit | B/UI | 结论 |
|---|---|---:|---|---|
| L01 首轮 | `development-ec8c8d4986` | 1 | —/— | `infra_error / tester-provider-failed`；`ReadError`，22453 ms，无 HTTP 状态 |
| L02 首轮 | `development-aeb9536cca` | 1 | —/— | 同类 `ReadError`，21437 ms，无 HTTP 状态 |
| L01 复验 | `development-82a0d91f95` | 0 | true/true | 通过；复合 inquiry 展示实际生效；capabilities（响应、预期 abort、非预期 status 0）= (2,0,0) |
| L02 复验 | `development-b3212410bf` | 1 | false/false | `sut_failure / canary-backend-state`。创建会话与两次 POST `/turns` 均 200，随后 UI 仍 `sid=null, entry=true`；需排查路由跳转及落定时机 |
| L03 扩展 | `development-232cca452a` | 1 | —/— | `INVALID_TRIAL / simulator_error / tester-invalid-scenario-input`；两次框架内尝试冷 wire 均 200、0 send，未覆盖多行价格与交接 |
| L04 扩展 | `development-c2348a96fd` | 1 | false/false | `sut_failure / canary-backend-state`；`lead` 首次 POST `/procurement-intake` HTTP 200、`status=forbidden`，未到冲突与撤回 |
| L05 扩展 | `development-e9d383ae99` | 1 | true/true | **业务通过**：`assessment.verdict=passed`，`offboarding / can_start=false`，0 会话、0 写入；外层 `observed_canary()` 假设 `open` 后须 `switch-role`，将题记为 `invalid`。`freeze.json` 的 `exit_code=0` 是内层结果，非外层 launcher 退出码 |
| L06 扩展 | `development-e0e2cde93e` | 1 | —/— | `INVALID_TRIAL / simulator_error / tester-invalid-scenario-input`；两次框架内尝试冷 wire 均 200、0 send，未覆盖硬库存及政策断言 |

首轮 ReadError 证明的是传输中断，不是业务失败，不能据此判定主机代理或上游具体故障。L02 和 L04 是实测断言失败，根因仍待定位；L03/L06 是输入校验失败，不计产品通过或产品失败。L05 的业务证据不可抹掉，但也不能把 launcher 失败计为整题通过。L01 的 capabilities 指标没有发生实际在途 abort；实际取消/角色竞态由离线测试覆盖，不将其外推为线上已验证。

## 7. 工程修复、零费复核与放行条件

工程改动覆盖：复合 inquiry 保留、capabilities 请求取消与竞态防护；关键自建 HTTP client 显式不继承环境代理，开发验收抓取脱敏传输诊断；Stage 4 固定 30 s 调研窗口与隔离 OPA 传递，先保存草案再 prepare，单独核对 dry-run 与业务操作；RAG 显式 opt-in、请求硬上限及批次契约；独立扩展预算、Tier 2 从 checkpoint 仅追加缺项。报告阶段未再发起付费调用。

| 最终零费检查 | Exit | 结果 |
|---|---:|---|
| `.venv\Scripts\python.exe -m ruff format --check`（指定 15 文件） | 0 | 15 文件格式合规 |
| `.venv\Scripts\python.exe -m ruff check`（同一 15 文件） | 0 | 全部通过 |
| `node --check scripts/procurement_conversation_acceptance_browser.mjs` | 0 | 语法通过 |
| `npm --prefix apps/web test` | 0 | 50 文件、533 测试通过（21.25 s）；有 Vue prop 告警 |
| `npm --prefix apps/web run build` | 0 | `vue-tsc`/Vite 通过，98 模块 |
| 指定 11 文件 `.venv\Scripts\python.exe -m pytest ... -q` | 0 | 145 通过、7 跳过（51.14 s） |

**放行前的修复清单：**

1. 产品/前端：复现 L02 创建会话后仍留在入口的时序，区分导航未发生与浏览器采样过早；查明 L04 `lead` 首轮拒绝由角色、资源、授权还是请求分类触发，不放宽权限绕过。补足冲突与撤回的真实浏览器证据。
2. 上游稳定性：保留 V14 r4 原始记录，复核传输故障与 Tier 2 复验方案。不得因一次 infra 将完整五轮标记为通过，也不使用余额自行重试。
3. 测试框架：让 `observed_canary()` 按具体场景判定合法操作序列，避免误伤无角色切换的 L05；用语义等价的自然中文覆盖 `validate_extended_input()`，让 L03/L06 能实际进入业务步骤，且不放宽业务不变量。修复后经人工批准再安排针对性实测。

未覆盖边界：L02 的稳定会话落定、L04 的冲突与撤回、L03/L06 真实发送后的业务链、浏览器线上在途取消、五轮零 infra 的稳定性。这些不能由静态检查或回放代替。当前交付报告供人工复核，不是封板签字。
