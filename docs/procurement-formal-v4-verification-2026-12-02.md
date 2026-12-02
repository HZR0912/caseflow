# 采购助手方案 A 与 formal-v4 验证（2026-12-02）

**不能封板**。首轮 `formal-v4-68ff6f5bbd` 在同一冻结构建（`unchanged: true`）下取得核心 **5/6**、全新保留集 **10/12**、硬阻断 **0**，退出码 `1`，判定 `requires-review`。相较前两轮 `formal-v2`（3/12）与 `formal-v3`（3/12），自由对话保留集通过率从 3/12 提升至 10/12，产品侧翻译官真实执行 27 次模型调用，但未达到放行门槛（要求核心 6/6 且保留集 ≥ 11/12）。已保留全部原始日志、台账与锁原件，未重跑正式题集，未做任何追加收费调用。

## 用户问题与可用流程

在 `model-enabled` 模式下，员工与负责人可在助手入口直接输入自由语序、自然中文商品名（如“持续集成工具”“设计工具许可证”）及带预算上限的采购诉求。`G01`、`G06`、`G10` 三类只读目录查价均返回带非约束参考价声明的卡片且零会话、零报价；`G02`、`G04`、`G08` 完成多轮补槽与草稿保存；`G03`、`G11` 保留预算上限并在预演阶段真实触发超支拦截；`G05`（`intern` 无采购权限）与 `G09`（`lead` 跨部门代办 `back_emp`）均发送真实 HTTP 请求、保留用户原话并展示明确中文拒绝，保持零写入；核心交付、改单、暂缓、查价与权限场景 `C01`/`C03`/`C04`/`C05`/`C06` 均通过（`C04` 服务启动零异常）。

当前仍阻塞封板的三项缺口：`C02` 在已有草稿上发送未指明商品的追加语时，翻译官将数量覆盖为 1 而非触发追加选品追问；`G07` 在入口被归入条件复用路径触发 `condition_not_met` 且未给出可续问追问；`G12` 在多轮补槽阶段未能将使用人稳定写入草稿并在第 4 轮缺少带追问标记的回复。

## 修改与契约

本轮零新增外部 Agent 框架，复用现有 `ConfiguredModel` 与 `StrictModel` 落地“模型结构化翻译官 + 确定性执行与风控（方案 A）”，未修改历史迁移（含 `0039_procurement_budget_readback.py`）、OPA 业务策略、提交/幂等/审批/账本/收据语义，也未改动入职/离职/转岗多轮逻辑与四个非采购入职文件。

1. **后端翻译官与锁外切点**：
   - 新增 `core/assistant/procurement_interpreter.py`：定义严格 `ProcurementInterpretation(StrictModel)`（`schema_version=1`、10 类动作枚举、仅接收当次真实目录 SKU、绝不注入员工通讯录）与 `ProcurementInterpreterModel(ConfiguredModel)`（仅覆写 `envelope()`，设置 `temperature=0`、`response_format={"type":"json_object"}`、`max_tokens=450`、防提示词注入与字节上限检查；不覆写 `complete()`，确保 `guard_product` 自动计量拦截）。
   - `core/assistant/contracts.py` 增量扩展 `ProcurementIntake`（`item_id`/`unified`/`state`/`intake_key`）与 `Turn`（`intake_key`），保持旧调用向后兼容；`apps/api/procurement_inquiries.py` 扩展会话内显式 `policy` 只读咨询。
   - `apps/api/assistant.py`、`core/assistant/service.py`、`core/assistant/procurement_conversation.py`、`core/assistant/procurement_dialogue.py`：所有模型 HTTP 调用严格位于 `approvals.session("assistant:" + sid)` 会话锁与 `conn.transaction()` 数据库事务之外；`create` 的 `check_intake` 保持纯确定性（0 次模型调用）；通过进程内有界 `INTAKE_CACHE` 与逐轮 `intake_key` 消除 `clarify -> ready -> create -> turns` 重复计费；`intern` 与跨部门 `back_emp` 必经确定性 `admit` 与 `recipient_scope_blocked`（保持 `unknown == back_emp` 四键精确相等不变量，`RECIPIENT_SCOPE_REPLY` 补充“不在可办理范围内，暂不能代办”）。
2. **前端单一入口收口**：
   - `apps/web/src/procurement-inquiry.ts` 与 `apps/web/src/AssistantConversation.vue`：在 `modelAvailable === true` 时撤掉前端 `inquiryTopic` 和关键字正则提前截胡，将自由文本与 `entrySlots` 统一发往 `POST /v1/assistant/procurement-intake`（`unified: true`），保留显式按钮快路径、纯肯定词防误触提示与 `modelAvailable === false` 离线规则降级；所有只读咨询、权限拒绝、闲聊/越界与跨业务卡片均在 `inquiryHistory` 保留用户原话并清晰渲染；目录查价卡片补充非约束参考价提示。
3. **`C04` 启动稳定化与 `formal-v4` 基础设施**：
   - `scripts/procurement_conversation_acceptance_services.py` 与 `tests/procurement_conversation_acceptance.py`：改由子进程绑定 `127.0.0.1:0` 实端口并原子写入端口文件，再顺序启动 `supplier -> api -> worker`，捕获子进程 `stderr` 至 `runtime/`，并在 `close()` 先优雅终止后兜底回收。
   - `scripts/procurement_formal_budget.py`、`scripts/procurement_conversation_acceptance.py`、`tests/fixtures/procurement_conversation_formal_v4.json`、`tests/test_procurement_formal_v4.py`：新增 `--formal-v4`、全新 12 题保留集 `G01`–`G12`（与 D/E/F 原句及用途零重复）、独立锁 `formal-v4-retained-live.claim.json` 与共享台账 `formal-v4-budget.json`（150 次 / USD 1.50 / 单轮 USD 0.06）；同时修复验收服务启动时遗漏 `ASSISTANT_BUDGET_ID` 与 `ASSISTANT_BUDGET_USD` 导致前两轮产品侧 `modelAvailable` 恒为 `false` 的缺陷。

## 复现、失败与复验

所有零收费确定性门禁在执行 `--formal-v4` 前全部通过（命令、退出码与原始日志 SHA-256 见同名 selections JSON）：

1. **静态检查与策略**：`ruff format --check .`（720 文件，exit 0）、`ruff check .`（exit 0）、`openpolicyagent/opa:1.4.2 fmt --diff --fail`（exit 0）与 `opa test`（73/73，exit 0）。
2. **后端非集成单测**：首跑暴露 `apps/api/assistant.py` 向 `test_p0_assistant_version_recovery.py` 的 `_StubConversations.turn` 传参不兼容（4 例失败），以 `isinstance(service, Conversations)` 修复后复跑全量 `pytest -m "not integration"` 1151/1151 通过（exit 0），后续小改动后定向复验 `formal_v2`/`v3`/`v4` + `procurement_interpreter`（20/20，exit 0）及验收非实时单测（11/11，exit 0）。
3. **前端套件与构建**：`npx vitest run --maxWorkers=2` 49/49 文件、498/498 用例通过（exit 0），`npm run build`（含 `vue-tsc --noEmit`）通过（exit 0，产物 `dist/index-ClWXWdD9.js`）。
4. **独立只读审查与复审**：首轮审查拦截 3 项真实浏览器路径阻断缺陷（Turn 0 因 `facts={"procurement_item_id":...}` 跳过 `interpreted`、多轮 `clarify` 缺逐轮 `intake_key`、`design-seat` 查价缺非约束参考价文案）；一轮修复并补齐前后端回归测试后，审查子代理复审给出 **SIGN-OFF（0 BLOCKING）**。
5. **采购隔离集成回归**：27 文件采购大组初跑 358 passed / 3 failed（仅因 `test_t15` 启动早于 `pywin32` 路径补齐报 `No module named 'pywintypes'`）；补齐路径复跑 `test_t15_allocation_unknown_verification_integration.py` 109/109 通过（exit 0），审查修复后复跑 `test_procurement_interpreter_integration.py` 5/5 通过（exit 0），各批次自有临时库均已自动清理。
6. **离线开发级浏览器验收**：`--development --rules-only`（`development-105d80601e`）核心 C01–C06 6/6 通过，`unchanged: true`，exit 0，临时库已清理。

## 页面证据与失败根因分析

唯一一次真实模型冻结验收 `formal-v4-68ff6f5bbd`（退出码 `1`，`unchanged: true`，耗时 584.26s，临时库已由 `verify_integration` 删除）：

- **通过项（15/18）**：核心 `C01`、`C03`、`C04`、`C05`、`C06`（5/6）；新保留集 `G01`、`G02`、`G03`、`G04`、`G05`、`G06`、`G08`、`G09`、`G10`、`G11`（10/12）。零 `service-start` 故障，零硬件/权限/写入硬阻断。
- **`C02` 失败（`append-no-visible-prompt`）**：`R3` 保存 2 席 `ci-seat` 草稿后，`R4` 发送未指名商品的追加语，翻译官输出 `action="procurement_apply", quantity=1, item_id=None`，`merge_interpreted_procurement` 将既有 `ci-seat` 数量覆盖为 1，压制了规则层对“未指定追加商品”的澄清追问。
- **`G07` 失败（`tester-no-visible-followup`）**：`R1` 的 `POST /v1/assistant/procurement-intake` 返回 `status="condition_not_met"`。翻译官将含复用偏好的表述标为 `prefer_reuse=True`，入口将其映射为硬条件 `intent="conditional"`，在零可复用 `design-seat` 时直接返回 `condition_not_met` 且未附带可继续回答的追问。
- **`G12` 失败（`tester-no-visible-followup`）**：`R1` 正确识别 `design-seat` 与用途 `"视觉定稿"`，`R2` 正确补齐数量 2，但 `R3`–`R4` 后 `people` 仍保持空数组且 `R4` 页面未产出命中测试员追问正则（`请|？|还差|缺少|待明确`）的新追问，导致未收敛。

## 真实与替身边界

- **真实模型验收**：`formal-v4-68ff6f5bbd` 使用真实大模型、真实隔离 PostgreSQL、真实 OPA、真实 MockCorp（`mcp_stdio`）与真实 Edge 浏览器，未拦截或伪造任何 HTTP 响应，但不是企业生产环境。
- **共享台账明细**（`tmp/procurement_conversation_acceptance/formal-v4-budget.json`，上限 150 次 / USD 1.50 / 单轮 USD 0.06）：
  - 合计预留：**45 次**，累计预留 **USD 0.36000000**（全部按 USD 0.00800000 保底档记账，不可视为供应商实际账单）。
  - 独立测试员侧（`G01`–`G12` 共 18 次 `send`）：**18 次**，预留 **USD 0.14400000**。
  - 产品翻译官侧（`ProcurementInterpreterModel` 经 `guard_product` 拦截）：**27 次**，预留 **USD 0.21600000**。
- **替身测试**：后端 `test_procurement_interpreter.py` 与 `test_procurement_interpreter_integration.py` 使用显式 `ScriptedInterpreterModel` / `httpx.MockTransport`；前端 Vitest 使用内存 API 桩；`--development --rules-only` 使用 `PLANNING_PROVIDERS=[]` 规则模式。上述确定性结果均单独归类，不冒充真实模型成绩。

## 兼容与可重复场景

离线单测、前端 Vitest/构建、27 文件采购隔离集成回归及 `--development --rules-only` 均可随时零收费复跑；`formal-v2`、`formal-v3` 与 `formal-v4` 均已由独立锁保护，严禁重跑旧正式题集。

## 未覆盖边界与交接入口

- **未覆盖边界**：未测 390px 窄屏独立超时、跨会话自然语言回顾上周历史表单、入职/离职/转岗多轮逻辑，以及上述 `C02`/`G07`/`G12` 修复后的全新独立题集复验（需新题集与新预算授权，不得重跑 `formal-v4`）。
- **最新本地公司演示实例**：会话 `de9cbb96806644dc9033aad563fb2a8d`（命令 `.\.venv\Scripts\python.exe -m scripts.procurement_chat_demo start --company --no-model`），入口 `http://127.0.0.1:63727/approvals#/assistant`，`/healthz` 返回 `200`，浏览器加载的 `/approval-assets/index-ClWXWdD9.js` SHA-256 为 `aea5c0a4ded98ab64ed13a232df556b7ab2aa4a43803da367291c7eabbe5add7`（与实例构建及 `apps/web/dist/` 完全一致）。开启真实模型时的等价命令为 `.\.venv\Scripts\python.exe -m scripts.procurement_chat_demo start --company`（将从 `.env` 内存加载配置）。
- **封板前停止点**：请按 `docs/procurement-role-handoff-acceptance.md` 亲自复核；本代理未代填签收表，未执行提交、推送或打封板标签；采购待提交清单见同名 selections 的 `procurement_files`（已排除 4 个非采购入职文件）。
