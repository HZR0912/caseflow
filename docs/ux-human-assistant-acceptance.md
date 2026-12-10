# 采购对话助手实机验收（U7）

以 `tmp/sol_swarm_plan/ux_human_exam.md` 为验收合同。**当前 deterministic 尚未通过，live_guarded 未执行。** 当前证据及阻断详见 [实机报告](../tmp/ux-human-assistant/report.md)。

## 执行确定性门禁

准备已编译的 `apps/web/dist`、Node/Playwright、真实 Edge（Windows）或 Chromium（其他平台）、OPA、独立的 PostgreSQL `127.0.0.1:15432`（`caseflow_verify` 管理角色）和 Redis `redis://127.0.0.1:16379/12`。由验证环境提供 `DATABASE_URL`。新题库会将测试夹具和子进程切到独立的无 `.env` 运行目录；旧题库还要求源码快照本身无 `.env`。不得读取、移动或删除用户的 `.env`。

```text
npm --prefix apps/web run build
node --check scripts/ux_human_assistant_browser.mjs
python -m pytest tests/ux_human_assistant_browser.py -k "deterministic and (Q1 or Q2 or Q3 or Q4)" -q
python -m pytest tests/ux_human_assistant_browser.py -k "deterministic and (Q5 or Q6 or Q7 or Q8)" -q
python -m pytest tests/batch1_procurement_browser.py tests/rollback_aftercare_browser.py -q
python -m pytest tests/procurement_conversation_acceptance.py -k 'not live_case' -q
python -m pytest tests/test_live_llm_budget_guard.py -q
```

确定性进程关闭付费模型（`PLANNING_PROVIDERS=[]`、`ASSISTANT_MODEL_ENABLED=false`）。Q3 调查和 Q4 重复行用仅限指定回合的进程内 `httpx.MockTransport` 重放解释器响应，区分于实付调用；采用生产调查工具、库存、条件核验、会话事务和真实页面。不使用替代 Vue 状态或写 API。每个子题迁移并销毁独立验证库；库存漂移只改验证供应商 fixture。业务步骤在 `#/assistant`；Q6/Q7 只有审批和已提交原单核对可进入工作台，并在证据中记角色和理由。

## 子题清单

| 题 | 检查点 |
|---|---|
| U-Q1（3） | 延后分配同页预演提交；单席空名单、复用实名不齐分别拒绝，补齐后解锁。 |
| U-Q2（3） | 对话补人、文字取价、同页确认；表单多选、用途清空和逐行阻断；超预算不落方案。 |
| U-Q3（5） | 库存 2/3、足量后漂移重读、无预算条件句、旧路径纯咨询与带预算采购。 |
| U-Q4（2） | 待选与重复行、行 ID 增删改、旧方案失效、取消优先复用；硬性复用不可降级。 |
| U-Q5（4） | 版本保存、撤销、还原、重置；双标签真冲突、版本 0 业务拒绝、丢响应按原确认恢复。 |
| U-Q6（3） | 普通与高额审批去向、提交后口语追问、独立审批与终态；待指派不列候选。 |
| U-Q7（5） | 助手内换绑、退席、缺项说明；未交付、越权及结果未知保护。 |
| U-Q8（1） | 撤销延后分配、补人、改用途；否定与假设零取价；明确取价、对话提交仍需确认、未发送文字锁。 |

## 证据与判定

`tmp/ux-human-assistant/<run>/<case>-deterministic/` 保存 `steps.json`、`result.json`、脱敏截图和每步 supplier/DB 计数。先查 `result.json` 的 `first_failure`，再查同阶段的截图、`steps.json` 的实际/预期增量及路由。报价签发、签名校验、proposal、confirmation、submission、审批申请、售后案件、订单、付款、交付及退款分别计数。访问码、Bearer、供应商报价签名、原始确认键和未筛选响应不写入证据。申请号和原键通过别名/摘要关联。断网仅丢失真实响应，保留原操作；恢复核对不得增加 durable 写入。

只有所有确定性子题及既有回归为绿方可签署第一门禁。红灯记录真实缺陷及首个失败断言；没有执行到后续步骤不能算通过，也不把驱动定位错误记作产品缺陷。

## 真实模型门禁（另行授权）

`live_guarded` 不属于本轮执行范围。仅在审查确定性结果并获得独立授权后，从无 `.env` 运行环境按保留预算执行。须复用 `scripts/rollback_live_llm_guard.py` 和现有 `tmp/sol_swarm_plan/live_llm_budget.json`，不得创建、重置、退还或改写账本。已认领的 launch 需先由授权人员完成续用裁定，提供 `CASEFLOW_UX_RESUME_APPROVED=yes`；模型设置由授权进程环境提供（`CASEFLOW_UX_LIVE_PROVIDER_JSON`），不传入浏览器。须锁定授权 host 与 `phuketcore / gpt-6.2-sol`；安全核验不足、预算不足、未知 usage 或未取得有效真实模型 HTTP 200 的步骤均不能通过。预留额不等于实际费用。
