# D3 第四批真实模型复验与步骤协议修复

日期：2026-11-07，Asia/Shanghai。证据目录：tmp/d3-real-model-r4-20261107-175952。

## 用户问题与结果

用户在本对话明确批准修复后的两个样本、最多6次调用、USD0.12总额、USD0.06单轮的一批复验。批准ID为d3-approved-r4-20261107-175952-6calls。执行一次，1 passed / 1 failed，退出1，未自动追加收费调用。原预算账本与源码在付费运行期间没有改变。

reuse通过：真实DeepSeek Flash依次查询商品和可复用许可，提出reuse_license，mode=model/status=completed，候选不可执行、需明确确认；申请数0，供应方业务快照不变。

empty失败：完成商品和空许可查询；第三次响应finish_reason=stop，正文223字符，JSON语法合法，但Decision根级业务校验返回value_error，系统structured/waiting。申请数0，业务快照不变。其原因不同于r3的length加空正文，也没有恢复重验拒绝。本批未再出现length或空正文问题，这不构成对未来响应的保证。

两例各3次调用，共6/6。usage费率估算empty USD0.00250740、reuse USD0.00256620，合计USD0.00507360；预留USD0.02589150。估算不等于供应商最终账单。预算账本已claim，不能再次启动。

## 定位与事实边界

代码中Decision根级model_validator只有两条拒绝规则：query_step_cannot_claim_unobserved_conclusions及next_step_required。本次诊断没有保存具体规则名，真实原始响应亦未保存，因此只能限定到这两条规则，不能断言模型具体混用了哪几个字段。

发现并确定性复现了一个独立协议缺陷：Decision.model_json_schema()原本没有导出这两条model_validator约束。发给模型的schema允许查询与候选/事实/问题同时出现，也允许只有intent或facts而没有下一步；相同数据随后被服务端拒绝。新增测试中8种非法步骤均被旧schema接受，2项规则诊断缺失测试也失败；修复前为10失败/7通过。该组使用构造样本，不是历史真实响应重放。

另一个可直接检查的指令问题是SYSTEM将无许可情况描述为查询商品并请求报价，未明确区分candidate.action=request_quote与立即调用quote工具，容易与用户本轮只建议、不实际询价的要求混淆。这是指令歧义，不声称已证明其导致本批具体响应。

## 修改与契约

- core/assistant/protocol.py：在导出schema增加与既有one_step校验一致的anyOf约束；查询步骤不能附带结论字段，非查询步骤必须有候选或非空问题。保留原服务端校验，未放松任何断言。SYSTEM明确建议询价与实际询价的区别，遵守用户本轮只建议的范围，不重复查询已有商品。
- core/assistant/model_diagnostics.py：根级value_error只额外记录上述两条允许列表中的规则名。未知异常内容、业务原值和隐藏推理仍不保存。
- tests/test_d3_decision_schema.py：校验JSON Schema与服务端接受/拒绝集合一致，以及诊断规则允许列表与隐私边界。

Flash thinking=disabled、900输出token、原调用/费用/时间上限、来源校验、授权和明确确认均保持。新增schema和提示文本仍由原请求长度与费用预留计算覆盖。没有修改迁移、策略、账务、旧报告、密钥配置或旧账本。

## 验证与证据

修复前构造测试10失败/7通过，日志schema-before.log保留。修复后schema、模型响应及预算单元44项通过，日志schema-unit-after.log。初次Ruff/格式检查失败已保留，修正本次新增行格式后，语法编译、Ruff、格式检查全部退出0，见static-final.json。语法编译不称静态类型检查。

修复后的D3完整集成、schema一致性、新响应/恢复诊断和D4/D5观察路径61项通过，pytest用时514.46秒，验证器总用时549.36秒，退出0，见fix-integration.json及同名日志。确定性组明确PLANNING_PROVIDERS=[]，模型为显式替身，不计真实模型通过。单元与集成组有覆盖重叠，不相加为唯一测试总数。

付费与集成批次均仅经scripts.verify_integration创建随机自有PG数据库，head→base→head并清理本库。付费批次真实DeepSeek API参与，组织/资源为MockCorp夹具，业务API为ASGI；本轮没有新增浏览器、MCP或生产SaaS验收。

## 未完成项

本批真实模型验收未通过。已直接修复可复现的schema/服务端约束不一致及指令歧义；修复后未再次调用收费模型，不能把构造测试通过当作真实模型通过，不能将r3、r4各成功一例拼成最终通过。

本批调用全部用尽，无自动追加重试。下一次真实模型验证仍需新的明确批准；需同时验证empty/reuse，不能跳过失败分支或修改成功标准。D4已有工程成果保留，可进行不依赖本结论的工程检查；D3/D4正式模型验收保持未完成。历史恢复间歇问题仍仅有未重现与诊断改进证据，未宣称根治。
