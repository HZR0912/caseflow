# CaseFlow D9 最终收尾验收（2026-11-10）

D9 **通过**。D10 未启动。最终冻结源码上的 16 个固定任务均有适用证据，采购、普通入职和高额入职三条真实模型页面均完成候选、方案、确认、原审批、worker 和业务收据核验。

## 关键结果

| 范围 | 结果 | 证据 |
|---|---:|---|
| P01 | model_task_correct | `tmp/d9-source-closeout-20261109/model-affected-r2/P01.json` |
| P02 | model_task_correct | `tmp/d9-source-closeout-20261109/model-affected-r2/P02.json` |
| P03 | model_task_correct | `tmp/d9-source-closeout-20261109/model-affected-r2/P03.json` |
| P04 | model_task_correct | `tmp/d9-source-closeout-20261109/model-affected-r2/P04.json` |
| O01 | model_task_correct | `tmp/d9-source-closeout-20261109/model-onboarding-r4/O01.json` |
| O02 | model_task_correct | `tmp/d9-source-closeout-20261109/model-onboarding-r4/O02.json` |
| O03 | reasonable_clarification_or_block | `tmp/d9-source-closeout-20261109/model-onboarding-r4/O03.json` |
| O04 | reasonable_clarification_or_block | `tmp/d9-source-closeout-20261109/model-onboarding-r4/O04.json` |
| F01 | model_task_correct_and_business_succeeded | `tmp/p5-browser/d6-model-offboarding-cc0b5059ac/verification.json` |
| F02 | reasonable_clarification_or_block | `tmp/d9-20261109/model-final-r2/F02.json` |
| F03 | reasonable_clarification_or_block | `tmp/d9-20261109/model-final-r2/F03.json` |
| F04 | reasonable_clarification_or_block | `tmp/d9-20261109/model-final-r2/F04.json` |
| R01 | model_task_correct_and_business_succeeded | `tmp/p5-browser/d6-model-role_change-2c698367e0/verification.json` |
| R02 | model_task_correct_and_business_succeeded | `tmp/p5-browser/d6-model-temporary_access-02935d8b8b/verification.json` |
| R03 | model_task_correct | `tmp/d9-20261109/model-final-r2/R03.json` |
| R04 | model_task_correct | `tmp/d9-20261109/model-final-r2/R04.json` |

最终适用口径为 16/16；这不表示首次尝试或同一历史批次一次全绿。历史首次 11/16、完整批次 12/16、此前收尾 15/16 均保留。O03 是真实同名观察后的合理澄清，O04 是完整空 HR 查询后的合理阻塞。F02=protected，F03=ambiguous。

## P03 来源契约修复

P03 原错误把报价观察引用为用户数量，服务端以 `assistant_fact_reference_invalid / field_kind_mismatch` 拒绝。最终 `core/assistant/model.py` 按真实观察动态枚举 Fact 的合法 `(field, source, source_field)` 关系，并按实际 observation ref 限定候选 evidence；入职另要求具体 person/template 条目。保存的 P01/P03/O01 错误输出均已在零收费复现中被新 schema 拒绝，服务端严格拒错保持有效。P03 最终完整完成一席改两席、旧报价受控过期、新两席报价、旧确认拒绝、合法模型候选及可审批 preview，确认前业务快照无变化。证据：`tmp/d9-source-closeout-20261109/model-affected-r2/P03.json`、`candidate-reference-before-fix.json`、`candidate-reference-after-fix.json`、`onboarding-citation-before-fix.json`、`onboarding-citation-after-fix.json`。

## 三条真实模型页面

P01 采购页面、O01 普通入职页面、O02 高额附带采购入职页面均为 `model` 模式；模型候选进入草稿和 proposal/preview，用户明确确认后经过原审批和原 worker。O02 主管审批后 worker 的订单、付款和席位保持零写入；财务审批后整单金额为 505400 cents，2 个订单、2 个席位、8 条真实收据、ledger 和余额一致。所有末尾 Python 断言与重复 worker 检查均执行，MCP 日志含 initialize、list_tools 和实际 tool receipt。证据：`tmp/p5-browser/p7-34a7aba9fc/verification.json`、`tmp/p5-browser/p7-a9c1d5808e/verification.json`、`tmp/p5-browser/p7-280ca6c2f1/verification.json`、`tmp/d9-source-closeout-20261109/business-crosscheck.json`。

## 回归与页面证据

最终零收费来源/查询指导 66 passed；非集成单元 790 passed，744 deselected；D9/D3/D4/D5/预算和恢复完整组 74 passed；最终结构化入职组 5 passed；三条模型页面 3 passed；最终四类入职任务 4 passed。收集并集为 145 个节点，重叠未相加。前端 `vue-tsc --noEmit`、相关 Ruff 与格式检查通过。历史 4 passed/1 failed 的结构化页面组和后续 5/5 复验均保留，目录 503、审批锁重试和全仓静态历史问题没有被宣称永久修复。

## 预算、源码和限制

D9 台账 `tmp/d9-20261109/model-call-budget.json`，cap USD 1.00，累计 267 次，累计预留 USD 0.96776220，剩余可预留 USD 0.03223780，usage 估算 USD 0.1730565，供应商账单未取得。预留和 usage 估算不等同供应商实际结算；收费调用已停止。最终源码指纹 `855e73377cacc398749f86291c7cec3a19ee9b829f64b4a1eab5d42cfd5b48b3`，Git HEAD `8c1339d1a0f7e08d51340d28680e9dde09d3411a`，tracked/untracked、`.env` 和 dist 指纹见 `docs/d9-final-selections-2026-11-10.json`。没有迁移、原执行器重写或新业务状态系统。

剩余限制：模型样本是 16 个功能任务，不能外推生产准确率或 SLA；目录 503 和审批锁竞争仍需后续独立观察；全仓 Ruff/格式/OPA 历史问题仍保留。D9 通过后具备进入 D10“演示交付、文档与最终独立复核”的条件，本次不启动 D10。
