# D3 修复后真实模型验收通过及 D4 准入

日期：2026-11-07，Asia/Shanghai。证据目录：tmp/d3-real-model-r5-20261107-182759。

## 结论与实际可用流程

当前代码上的真实DeepSeek Flash两分支验收均通过，pytest结果2 passed，退出0。empty和reuse在同一批、相同代码上分别根据真实授权工具观察提出request_quote和reuse_license；均为mode=model/status=completed，不使用规则回退或模型替身。此前阻塞的D3真实模型两分支验收项可以关闭，下一项进入D4采购验收收尾。

用户在本对话授权调用次数无上限，允许继续测试、修复和复验。没有扩大费用授权：本次与r4共用USD0.12累计预留上限，扣除r4既有USD0.02589150后，本批费用上限为USD0.09410850，单轮仍为USD0.06。内部smoke保留每批6次的技术分组；这是执行批次大小，不是再次向用户申请调用次数。未修改或重置任何历史账本，未借用D5额度。第一批即全部通过，随后停止调用。

## 样本与证据

| 样本 | 真实观察 | 模型下一步 | 调用/工具 | 用量费率估算 |
|---|---|---|---|---|
| empty | catalog商品1项，licenses完整结果0项 | request_quote，引用e1.0/e2 | 3 / 2 | USD0.00277830 |
| reuse | catalog商品1项，licenses完整结果1项 | reuse_license，引用e1.0/e2.0 | 3 / 2 | USD0.00283350 |

每例均通过原断言：候选不可直接执行、需要明确方案确认、申请数0、供应方业务快照不变；逐字段核对订单、席位、余额、退款、账号、邮箱、代码仓库、项目、成员与工单等。所有6次响应finish_reason=stop且protocol=validated，无JSON、schema或恢复拒绝诊断。本轮只查证并提议，不实际询价、提交或付款；可复用库存由隔离夹具在业务快照基准前建立。

逐例原始脱敏JSON位于tmp/model-smoke-budgets/d3-826d5ea946d57f03545ce7b89eef5061e6a20e4f2b03af3a3c031277d9eb6e6d.evidence/empty.json与reuse.json。独立校验结果在本轮证据目录independent-evidence-check.json，检查观察顺序、完整性、分支动作、服务端裁决、用量及零业务写入，并与持久账本对账。没有拼接历史批次成功样本。

## 命令、费用与真实边界

通过既有安全配置读取模型；进程内设置新批准ID d3-unlimited-calls-20261107-182759-batch1及剩余额度，不改.env。先执行无网络预检，再执行.venv/Scripts/python.exe -m scripts.d3_model_smoke --approved。命令与退出结果见result.json，原始日志real-model-smoke.log；预检preflight.log中的authorized=false仅指该次预检未带--approved，付费批次有用户授权和账本claim。

pytest 2 passed，耗时27.78秒；完整验证器耗时48.45秒，退出0。随机自有caseflow_verify数据库执行head→base→head，finally删除本库。真实参与：DeepSeek API、PostgreSQL、OPA，以及ASGI业务API/MockCorp供应方测试夹具。未新增真实浏览器、MCP或生产SaaS证据。

本轮6次模型、4次只读工具调用；输入合计17330 tokens、输出344 tokens。按现有配置和usage估算USD0.00561180，保守预留USD0.02784810；估算不是供应商最终账单。r4加本次累计预留USD0.05373960，未超过USD0.12，剩余预留空间USD0.06626040。r2/r3为其他历史批准，分别保留原账本，不属于本次续办费用组。

本轮没有修改业务代码、测试断言、配置或迁移。基准源码、历史迁移、策略、旧预算与.env指纹全部保持。唯一head仍沿用0034_onboarding_batches，本批迁移日志核对到该版本。新增报告和机器清单，AGENTS.md更新当前状态。

## 既有修复验证及边界

本次运行使用r3的Flash thinking=disabled，以及r4的模型schema/服务端步骤约束一致性修复与询价指令澄清。r4修复后的44项单元、61项集成及语法/Ruff/格式检查已通过；本轮核对最终源码指纹后补齐真实调用，未重复运行这些确定性组，也不把它们记为本轮新增测试。失败历史保留，不倒推r2/r4缺失原始响应的具体内容。

本结果只关闭D3受控观察循环的两例真实模型验收；不是模型通用可靠率证明，也不能替代D4完整采购流程、D5 HR引用验收或D9多业务样本。历史恢复间歇问题未重现且已有诊断，不宣称其根因已被证明。下一项是核对D4既有实现并完成采购真实模型与页面验收，不从头重写D4，不以本报告宣布D4已完成。
