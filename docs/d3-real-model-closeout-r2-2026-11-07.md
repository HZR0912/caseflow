# D3 真实模型收尾 r2：有/无可复用许可（2026-11-07）

日期：2026-11-07，Asia/Shanghai。证据根：`tmp/d3-model-closeout-r2-20261107`。
本轮不启动 D6；未改历史迁移、策略、账务、审计、幂等键、签字与已发布制度。
本报告只追加事实，不修改 `docs/d3-real-model-closeout-2026-11-07.md` 等历史报告。

## 结论先行

- 用户已**明确批准** D3 真实模型预算：批准 ID `d3-approved-20261107-6calls`，最多 6 次模型调用、
  12 次只读工具调用、输出 ≤5400 tokens、**总额 ≤ USD 0.12、单轮 ≤ USD 0.06**。
- 唯一一次付费批次已执行（`real-model-smoke-r2-11`，exit 1）：**1 passed / 1 failed**。
  - `reuse`（有可复用许可）：通过全部原断言——真实模型 `mode=model`、`status=completed`，
  候选 `reuse_license`，零业务写入。
  - `empty`（无可复用许可）：第 3 次模型响应**不是合法 JSON**，安全诊断
  `reason=model_protocol_invalid`、`expected_relation=strict_schema`、`actual_relation=json_invalid`、
  `path=[]`；系统按设计降级为 `structured` + `waiting`，零业务写入、未提交。原断言 `mode == "model"`
  失败，未修改断言、未跳过、未重试。
- 账本：**6/6 次用尽**，`reserved_usd=0.02583030`（低于批准上限 USD 0.12）；失败不退款，
  **同一批准 ID 不可二次启动**。
- **D3 真实模型验收未通过（未关闭）**。确定性工程侧（32 例集成 + 2 例替身探针 + ruff）在本会话全部通过；
  工程修复与真实模型验收分别判定，替身结果不计为模型通过。
- 复验需要**新的明确批准（新批准 ID 与新上限）**。本轮不擅自追加调用、不换 ID 绕过额度、不重置账本。

## 一、用户问题与实际可用流程

D3 要证明：受约束的真实模型在采购查证中先查询、再依据**真实观察**选择下一步——查到可复用许可
建议复用，查证无许可建议取得报价；候选不可执行、须用户明确确认；全程零未确认业务写入。

本轮之后实际可用的是两分支的**真实运行证据**：

- 有许可（`reuse`）：真实 DeepSeek 完成 `catalog(ci-seat, 1 项) → licenses(e1.0, 1 项)` 两次查证，
  给出 `reuse_license` 候选；服务端裁决 `candidate_executable=false`、
  `requires_explicit_proposal_confirmation=true`，业务快照不变。
- 无许可（`empty`）：前两次查证正确（`catalog` 1 项 → `licenses` **0 项**），第三次模型调用没有返回
  合法 JSON，被判 `model_protocol_invalid` 并降级到结构化模式等待用户补充。该分支**没有**得到模型给出的
  `request_quote` 合法下一步，因此完整验收未达成。

## 二、修改与契约

- **无业务代码、迁移、OPA 策略、API 契约变化**。迁移 head 仍 `0034_onboarding_batches`（34 个迁移未改），
  本轮 `new_migrations=[]`；未改 `core/assistant/*`、`apps/api/*`、`policies/*`、`.env`。
- 新增证据：本报告、`docs/d3-real-model-closeout-r2-selections-2026-11-07.json`、
  `tmp/d3-model-closeout-r2-20261107/` 原始日志与清单、`tmp/model-smoke-budgets/` 账本（新产生）。
- `AGENTS.md` §6 / §12 阶段状态更新（该文件本就是未跟踪的阶段约定文件）。
- 密钥：仅经既有 `.env` → `apps/api/settings.py` 读取；`.env` SHA256 前后一致
  `0ee5812071515842092badb551044bf4228e1c70d30b03dc0121042671362a3b`；未在任何文档、代码、日志或命令中输出密钥值。

## 三、验证环境与真实/替身边界

本会话在 Linux 沙箱重建验证环境（workspace 挂载，未触碰 Windows `.venv`）：

| 组件 | 版本/方式 | 说明 |
|---|---|---|
| Python | 3.12.15（uv venv + `uv sync --frozen --extra dev`，exit 0） | 首次构建调用在工具 ~178s 上限处中断，续跑同一幂等命令完成；属环境构建，不计任何测试通过/失败 |
| PostgreSQL | 16.2 + pgvector 0.6.2（pgserver，superuser，CREATEDB） | 每次 bash 调用内启动，调用结束即停止 |
| OPA | 1.4.2 静态二进制（`opa version` exit 0） | 与上一轮 Windows 同版本；测试内真实 `opa run --server` |
| 模型 | `deepseek` / `deepseek-flash`，费率 0.3 / 1.2 USD 每百万 token | endpoint/key 只经现有配置读取；DNS/TCP 443 连通性实测通过 |

真实参与：PostgreSQL、OPA 进程、DeepSeek 真实 API（仅付费批次）、测试内真实 ASGI API 与 MockCorp 供应方夹具。
**替身边界**：确定性 32 例与 2 例探针显式设 `PLANNING_PROVIDERS=[]` / 使用显式 `ScriptedModel`
（`paid=False`、`mode=test_model`），属替身证据，不是模型通过；本轮不是浏览器验收，不新增 MCP 成功声明。
数据库一律经 `scripts.verify_integration`：付费批次建随机库 `caseflow_verify_6598d6e0432a4296885e0ef2a71243d1`，
完成 head→base→head 后在 finally 删除；未对演示/业务库执行 downgrade。

## 四、实际命令、退出码与证据

原始日志均在 `tmp/d3-model-closeout-r2-20261107/`，SHA256 见 selections JSON 与
`evidence-manifest-r2-14.json`（最终清单；12/13 为早期索引，保留不覆盖）。

| id | 命令（要点） | 退出 | 结果 | 日志 |
|---|---|---|---|---|
| env-build-00 | `uv venv --python 3.12` + `uv sync --frozen --extra dev`（续跑） | 0 | 依赖导入自检通过 | 沙箱 `env/logs/uv-sync.log` |
| env-probe-00a | `opa version` | 0 | 1.4.2 / Rego v1 | `env-probe-r2-00a-opa.log` |
| env-probe-00b | PG 只读探针（`show server_version` 等） | 0 | 16.2；vector 0.6.2；superuser+CREATEDB | `env-probe-r2-00b-pg.log` |
| model-preflight-r2-01 | `python -m scripts.d3_model_smoke`（现行未授权配置） | 0 | `authorized=false`，`blocking_reason=model_budget_not_authorized`，`network_calls=0` | `model-preflight-r2-01.log` |
| config-ready-r2-02 | 临时 env 覆盖（不写 `.env`），不带 `--approved` | 0 | `blocking_reason=null`，`authorized=false`，budget 0.12/0.06，`network_calls=0` | `config-ready-r2-02.log` |
| approved-blocked-r2-03 | 同覆盖但 `--approved` 且预算 ID 为空 | **1** | 记账前拒绝；账本目录未创建；`network_calls=0`（失败关闭实证） | `approved-blocked-r2-03.log` |
| deterministic-groupA-r2-04 | `verify_integration tests/test_d3_assistant_integration.py -k …` | 0 | **18 passed**, 14 deselected, 15.92s | `deterministic-groupA-r2-04.log` |
| deterministic-groupB-r2-05 | 同上，互补选择 | 0 | **14 passed**, 18 deselected, 17.11s | `deterministic-groupB-r2-05.log` |
| deterministic-full-r2-06 | 同文件整批（主证据） | 0 | **32 passed**, 30.86s | `deterministic-full-r2-06.log` |
| deterministic-cases-r2-07 | `verify_integration tests/d3_observation_ready_20261107.py -v -s`（替身探针） | 0 | **2 passed**, 6.23s，逐例 JSON 已产出 | `deterministic-cases-r2-07.log` |
| collect-smoke-r2-08 | `pytest tests/d3_model_smoke.py --collect-only -q` | 0 | 2 collected（**仅收集，不计通过**） | `collect-smoke-r2-08.log` |
| collect-default-r2-09 | `pytest --collect-only -q` | 0 | 1289 collected，不含 smoke/探针（**仅收集**） | `collect-default-r2-09.log` |
| ruff-r2-10 | `ruff check`（smoke/探针/runner 三文件） | 0 | All checks passed | `ruff-r2-10.log` |
| ruff-format-r2-10b | `ruff format --check`（两测试文件） | 0 | already formatted | `ruff-format-r2-10.log` |
| **real-model-smoke-r2-11** | `env ASSISTANT_MODEL_ENABLED=true ASSISTANT_BUDGET_ID=d3-approved-20261107-6calls ASSISTANT_BUDGET_USD=0.12 ASSISTANT_ROUND_USD=0.06 python -m scripts.d3_model_smoke --approved` | **1** | pytest `1 failed, 1 passed in 23.86s`；账本 6 次 / $0.02583030 | `real-model-smoke-r2-11.log` |
| evidence-manifest-r2-12/13/14 | 证据 SHA256 清单（14 为最终版，已逐项复验一致；12 未覆盖） | 0 | — | `evidence-manifest-r2-12.json` / `-13.json` / `-14.json` |

组间存在覆盖重叠（完整批 32 例包含 A/B 两组），**不把 18 + 14 + 32 累加**为唯一用例数。

## 五、真实模型批次细节（唯一一次）

- 批准依据：用户 2026-11-07 在本会话明确批准「6 次 / 总额 ≤ USD 0.12 / 单轮 ≤ USD 0.06」；
  批准 ID 已按建议值写入。启动前确认 `tmp/model-smoke-budgets/` 不存在（该 ID 从未使用）。
- 执行链：父进程预检 `authorized=true` → 账本 claim → `verify_integration`
  建 `caseflow_verify_6598d6e0432a4296885e0ef2a71243d1` → head→base→head → 2 例 → finally 删库。
- 账本 `tmp/model-smoke-budgets/d3-92c05284….json`：`launch_claimed=true`，`calls=6`，
  `reserved_usd=0.02583030`，逐次预留 0.0041142 / 0.0043254 / 0.0044403（empty 例 3 次）+
  0.0041142 / 0.0043254 / 0.0045108（reuse 例 3 次）。失败不退次数、不退款。

### reuse 例（通过）

原断言全部通过：`mode=model`、`status=completed`、`usage.known=true`、`2 ≤ tool_calls ≤ 6`、
候选 `action=reuse_license`、业务快照不变。说明：该例逐例 token 用量未在日志中捕获
（本次运行未启用 `-s`，pytest 对通过用例不显示 captured stdout；不重跑、不猜数）。
其调用次数与最坏预留以上表账本记录为准。

### empty 例（失败，原始捕获 stdout）

```json
{"case": "empty", "mode": "structured", "provider": "deepseek", "model": "deepseek-flash",
 "usage": {"model_calls": 3, "tool_calls": 2, "input_tokens": 7913, "output_tokens": 1453,
           "known": true, "reserved_usd": "0.01287990", "reported_estimate_usd": "0.00411750"},
 "status": "waiting", "reason": "model_protocol_invalid",
 "diagnostic": {"schema_version": "d3-evidence-v2", "path": [],
                "expected_relation": "strict_schema", "actual_relation": "json_invalid"},
 "observations": [
   {"ref": "e1", "tool": "catalog", "query": "ci-seat", "complete": true, "item_count": 1},
   {"ref": "e2", "tool": "licenses", "target_ref": "e1.0", "complete": true, "item_count": 0}],
 "model_next_step": {"action": null, "summary": null, "evidence": null},
 "server_verdict": {"candidate_executable": null, "requires_explicit_proposal_confirmation": null},
 "business_snapshot_unchanged": true}
```

判定：第 3 次模型响应的内容在根节点即不是合法 JSON（`path=[]` + `json_invalid`，
对应 `Decision.model_validate_json` 严格解析失败）；原始响应体按现有设计不落库、不落日志，
验证库已按规则删除，因此**根因只到"响应不是合法 JSON"这一层，不猜具体字段、不臆测响应内容**。
系统侧行为（拒绝、降级、零业务写入）符合既定失败关闭设计；但 D3 验收要求两分支都由模型完成，
故该例记为失败。

## 六、可重复成功场景与关键失败场景

可重复成功（均可原样重跑，不产生费用）：

```bash
# 环境（本会话沙箱；每次 bash 调用内启动 PG）
PLANNING_PROVIDERS=[] PYTHONPATH=. python -m scripts.verify_integration \
  tests/test_d3_assistant_integration.py -v --tb=short          # 32 passed
PLANNING_PROVIDERS=[] PYTHONPATH=. python -m scripts.verify_integration \
  tests/d3_observation_ready_20261107.py -v -s                  # 2 passed（替身）
python -m scripts.d3_model_smoke                                # 预检，0 网络调用
```

关键失败场景（本轮原始证据，不可用重试掩盖）：

1. `empty` 真实模型例：第三次响应非法 JSON → `model_protocol_invalid` / `json_invalid` → `waiting`。
2. `approved-blocked-r2-03`：已传 `--approved` 但授权配置不完整 → 记账与网络请求之前退出（exit 1，
   `network_calls=0`，账本目录未创建）；证明未授权不可误启动。

## 七、调用与费用记录

| 项 | 本轮 |
|---|---|
| 付费模型调用 | **6 次（上限 6，全部用尽）** |
| 最坏预留 | **USD 0.02583030**（批准上限 0.12；单轮 0.06 未超） |
| empty 例供应商口径估算 | USD 0.00411750（usage 上报） |
| reuse 例供应商口径估算 | 未捕获（未启用 `-s`；不猜数） |
| D3 账本 | `tmp/model-smoke-budgets/d3-92c05284….json`，`launch_claimed=true`，同 ID 不可再启动 |
| D5 账本 | 未动、未重置：`calls=5`、`reserved_usd=0.01790100` |
| 确定性批次模型成本 | 0（`paid=False`，预留 `0E-8`） |

## 八、未完成项、兼容边界与下一阶段依赖

- **D3 真实模型验收：未通过（未关闭）**。`reuse` 分支已有真实模型证据；`empty` 分支缺一次合法完成。
- 复验前提：**用户新的明确批准**（新批准 ID、次数与 USD 上限）。当前账本 ID 已 claim，不能复用；
  不换 ID 绕过旧额度、不重置旧账本。
- 可讨论的复验方式（本轮未实施、未选型）：同一代码再跑一次小样本以排除偶发；或在**不改断言**的前提下
  做传输层加固（例如解析前去除 Markdown 代码围栏——当前 `Decision.model_validate_json` 严格解析根节点）
  并先补确定性用例再申请新批次。任何加固都会改变模型协议容忍度，需用户确认后才可实施。
- D4 的"真实模型采购行为"与 D5 的真实模型项依赖 D3 准入，维持阻塞；D5 剩 1 次调用额度不变。
- 兼容边界：迁移 head `0034_onboarding_batches`；原 API 路径、确认提交、幂等键与对账语义未变；
  本轮未产生任何业务写入或已确认申请。
- 工作区：本轮开始时 458 条未提交/未跟踪（83 modified + 375 untracked），未做任何丢弃操作；
  本轮未修改任何 tracked 文件；新增仅本报告、selections JSON 与 gitignore 内的 `tmp/` 证据。

## 九、失败与复验原则执行说明

- 未 skip/xfail、未删用例、未放宽断言；失败批次如实记为失败，未重试。
- `collect-only` 两批均未计为通过；组间重叠未累加。
- 首次环境构建调用因工具 ~178s 上限中断，已按"环境构建非测试批次"记录，并以同一幂等命令续跑完成；
  未将其计入任何测试通过或失败。
