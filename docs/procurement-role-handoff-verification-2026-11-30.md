# 采购身份与待办验证，2026-11-30

[真人操作与签收表](procurement-role-handoff-acceptance.md) · [本机专用登录名单](../tmp/procurement-chat-demo/company-logins.md)。名单包含仅供本机使用的访问码，不属于分享证据。

## 可以复核什么

十人演示实例 `84e8cc9e0939444992174a2b38802c61` 保留运行，启用项目配置的 `gpt-6.2-sol`。两个部门共 4 员工、2 主管、2 HR，另有 1 上级主管和 1 共享财务。10/10 在真实浏览器登录、按各自身份读目录，并在刷新后重登。[登录证据](../tmp/procurement-chat-demo/company-login-check-a49cae79-cc6d-493c-bc72-a183ef4af3fc.json)。前端部未提交采购，留给真人操作。之前本轮启动的试验实例已停止；本轮没有停止用户既有演示。

| 后端部演示原单 | 核对结果 |
| --- | --- |
| `1263d2f0-694e-589c-9fb8-131637e86a70`，员工小额单 | 从采购表单提交，员工“我的事项”可见。同一窗口换号，另一部门主管无此待办；直属主管批准后待办消失。1 笔 ¥55 付款、1 席 CI 交给 `employee_03`。 |
| `03bd7723-ae74-530c-a693-6c2fd853ee48`，主管自提大额单 | `manager_02` 提交，不能自批。上级业务审批后、财务批准前，采购流水与下单前一致。`finance_01` 批准后恰增 1 笔 ¥5,198 付款，两条交付记录对应 `employee_03` 和 `employee_04`；上级、财务办完后均不再有该待办。 |
| `fda97ecb-e510-5058-81c4-f3c263aa477d`，聊天提交的重复采购 | 员工另购 1 席 CI。原部门已有同款，首次生成方案返回 `409`，没有创建正式申请。在同一聊天草稿填例外说明、重新报价后，从页面确认提交。主管通过正式审批接口批准；原单读回 1 笔 ¥55 付款、给 `employee_04` 的 1 席交付回执。 |

前两单的提交和审批都从页面点击，之后用原单详情与财务账本核对；第三单的审批使用正式 API。均为隔离供应商的业务数据，无真实支付。[换号与逐关检查](../tmp/procurement-chat-demo/handoff-57add2e1-bd7b-4b22-8590-b68ec19a1a6a.json) · [聊天提交后原单读回](../tmp/procurement-role-handoff/assistant-exception-result.json)。

三组真实页面原话也已核对：[只读询价、跨部门代办、预算](../tmp/procurement-role-handoff/chat-8f1c941a-69b6-48c7-84f6-9c60053a30a1.json)。询问“CI 席位多少钱？先别提交”答 ¥55，继续问“两席合计呢”答 ¥110；未新建办理会话或确认报价。前端部主管明确点名 `employee_03` 不能按该名单办理，未建单。员工说“最多 50 元”，草稿记下上限；按追问补齐使用人和用途后，¥55 报价超出 ¥5，没有可确认的采购方案。首次页面探针未补资料，按失败保留，不与后续通过合并。

## 回归和交付边界

工作树源码及前端输入[冻结前后哈希相同](../tmp/procurement-role-handoff/result.json)。15 个选定文件合计 [98 项采购与审批回归通过](../tmp/procurement-role-handoff/api.log)，临时库已清理。`vue-tsc --noEmit` 与演示前端构建通过。前端全量初次因系统临时目录写入失败，没有执行测试；切换到独立临时目录后，[48 个文件、480 项通过](../tmp/procurement-role-handoff/ui-local-temp.log)。

不作整仓发布签收。Python 全仓单测在收集阶段因历史 D9 用例缺少 `docs/d9-model-cases-2026-11-09.json` 而中断。单独排除该不可收集文件后为 [1,089 通过、2 失败](../tmp/procurement-role-handoff/unit-excluding-missing-d9-input.log)：拒绝原因解释映射尚未覆盖全部采购相关代码（含本轮 `assistant_procurement_recipient_scope_blocked`）；既有采购批次套件清单与测试预期不一致。聊天发生重复采购时，例外说明缺失仍显示内部错误码，需结合操作单补齐。未将这些项计作通过。

本轮仅签核上述采购身份和实际轨迹。没有重新跑全仓所有数据库集成，也没有重跑正式的 6 条核心与 12 条自由对话评测；[上一轮正式记录](procurement-conversation-verification-2026-11-30.md)保留原成绩。浏览器由脚本操作，不代替真人签字。其他业务不在本次职责验收范围。
