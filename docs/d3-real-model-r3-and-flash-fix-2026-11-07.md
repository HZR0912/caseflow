# D3 第三批真实模型复验与 Flash 输出模式修复

日期：2026-11-07，Asia/Shanghai。证据目录：tmp/d3-real-model-r3-20261107-174129。

## 实际结果

用户在本对话明确批准两个样本、最多6次调用、总额USD0.12、单轮USD0.06的一批复验。批准ID为d3-approved-r3-20261107-174129-6calls。已执行一次，结果1 passed / 1 failed，退出1，未追加任何收费重试。

empty分支通过：真实DeepSeek Flash完成商品和空许可查询，提出request_quote，mode=model、status=completed，需明确确认、不可直接执行，申请数0，供应方业务快照不变。

reuse分支失败：前两次商品/许可查询合法，第三次返回finish_reason=length、content_chars=0、content_utf8_bytes=0，解析位置offset0/line1/column1。服务端严格拒绝空正文，返回structured/waiting；申请数0，业务快照不变。没有恢复重验拒绝诊断。本次失败不能归因于此前间歇恢复问题。

两例各3次调用，共6/6次。按现有费率和响应usage估算分别USD0.00389190、USD0.00399270，合计USD0.00788460；这不是供应商最终账单。最坏预留USD0.02583030。账本已claim且耗尽，不能再次启动。

## 定位依据与修复

当前请求明确设置JSON object模式及max_tokens=900，但没有指定thinking。已读取供应商官方Thinking Mode及Chat Completion文档，文档说明省略thinking和reasoning_effort时默认启用思考模式，允许通过thinking.type=disabled关闭。官方文档也说明length表示达到生成或上下文长度限制。完整网页及来源记录保存在本轮证据目录。

本次直接观察到的是长度限制结束与空正文；结合请求配置及官方默认模式，判断默认思考模式与短JSON输出额度不匹配。没有读取或保存隐藏推理，不能声称掌握其内容或逐token分配，也不能倒推r2历史失败具有同一具体原因。

最小修复：core/assistant/model.py仅在provider.name为deepseek（忽略大小写）且model为deepseek-flash时，增加thinking={type: disabled}。其他模型请求不变。仍使用原900输出token上限、原3次调用上限、原费用预留计算、严格JSON/schema/来源验证和明确确认机制。请求新增字段纳入原UTF-8大小及费用预留计算。没有增加重试、放宽断言、修改历史迁移或修改本机安全配置。

tests/test_d3_model_diagnostics.py新增3项模拟HTTP契约测试，涵盖目标模型、同提供方其他模型、其他提供方同名模型。目标模型的模拟响应在缺少disabled时返回length及空正文，修复前1失败/2通过；修复后通过。该模拟验证请求配置和解析行为，不冒充真实模型响应重放，也不能代替修复后的收费验收。

## 验证与证据

付费命令、退出码、日志SHA256、当时源码及旧账本未变检查见result.json；该文件对应修复前的收费批次，后续修复记录单列。每例完整脱敏证据在新账本对应.evidence目录，保留成功与失败两例。

修复后语法编译、Ruff检查及格式检查退出0；模型诊断与持久预算27项通过，见fix-checks.json。语法编译不称静态类型检查。完整D3集成、新响应/恢复诊断及受影响D4/D5观察路径共44项通过，pytest用时396.25秒，验证器总用时426.50秒，退出0，见fix-integration.json及同名日志。各组覆盖存在重叠，不累计成唯一用例总数。

数据库批次仅经scripts.verify_integration创建随机自有库，执行head→base→head并清理本库。收费批次使用真实DeepSeek API、PG/OPA和ASGI业务API/MockCorp测试夹具。修复后集成测试明确PLANNING_PROVIDERS=[]，使用已声明模型替身；不新增浏览器、MCP或真实企业SaaS验收声明。

## 下一步与边界

本批真实模型验收没有通过。具体配置修复已经实施，修复后的真实模型效果尚未验证，不能把上一批reuse成功与本批empty成功合并为当前版本通过。

需要新的明确授权后，在修复后的代码上复验reuse、empty各1例；建议保持最多6次模型调用、总额USD0.12、单轮USD0.06，只执行一批。本批及原批次账本保持，不转移或重置额度。此次后续工作无需再次开发泛化诊断；若复验失败，直接按已保存的具体诊断处理。
