# C3 入职点选与刷新：独立页面验收（2026-11-18）

结论：最终包 `index-BBXB5zWi.js` 通过。实际点选「入职资源」及整页刷新后，对话气泡逐字保留完整原话；入职方案编辑器只带入入职分句，未混入离职分句的日期或仓库。最终包连同原 C3 离职、C6 只读指引一并复跑， [3 项通过](../tmp/assistant-closeout-browser-20261118/onboarding-final-03.log)（51.66 秒）。

## 同一样本的旧包与最终包

以 `hr` 登录，使用其本人的合格、已确认 HR 测试记录（到岗 `2026-11-20`，权限截止 `2027-01-19`，只读 `front` 仓库）。浏览器输入并发送：

> 给 Trusted emp 办离职 2027-03-01生效 仓库改为foreign-repo；给 Trusted hr 办入职 2026-11-20到岗 仓库改为front

离职分句置于句首，日期和仓库都与入职分句不同。两轮都实际点击「入职资源」，展开「修改建议」，读取表单，再整页刷新、重新登录同一会话，重复读取。浏览器核验了真实收到的 JS 字节 SHA-256。旧包与最终包使用同一验收脚本、同一轮后端及同样的夹具配方；此对照只比较前端构建。

| 检查项 | 旧包 `index-DvbgqGDB.js` | 最终包 `index-BBXB5zWi.js` |
| --- | --- | --- |
| 对话气泡，首次及刷新后 | 完整原话 | 完整原话 |
| `/onboarding-options` 提议、人员与可信模板，首次及刷新后 | `2026-11-20`、`front`、`hr`，无需变更 | 同左 |
| 办理单编辑器「入职采购用途」，首次及刷新后 | **整句带入**，含 `Trusted emp`、`2027-03-01`、`foreign-repo` | **仅入职分句**，精确等于「给 Trusted hr 办入职 2026-11-20到岗 仓库改为front」 |

旧包的具体回归是表单用途字段串入异句；真实 API 投影和可信模板行当时已正确，未观察到它们被替换。旧包在首次和刷新后都复现该缺陷，[专项运行预期失败](../tmp/assistant-closeout-browser-20261118/onboarding-old-03.log)。此前的 [旧包挂载尝试](../tmp/assistant-closeout-browser-20261118/onboarding-old-02.log) 因继承的共享静态挂载先匹配，导致旧 JS 404，未计入红灯。验收工具改为优先挂载冻结目录，未改产品。

## 查证范围与业务状态

最终包三次 `ScriptedModel` 输入均为入职分句；两次工具调用依次为 `people` 和 `templates`，只查 `hr`，并返回其 `front` 可信模板。首次四个非 GET 仅用于路由、创建会话、保存原句和运行查证。刷新阶段观察到 13 个 `/v1/` 请求，均为 GET；未重新执行模型。未点击「生成办理单」、HR 确认、提交或审批。67 张 PG 表逐表比较完整行摘要，只有 `memory_sessions`、`assistant_routings`、`assistant_turns`、`assistant_runs`、`assistant_events` 发生预期对话持久化；业务表、审计、盘点、收据与 MockCorp 状态均未变。旧包红灯也只有相同的对话持久化。

复用本地 PG、Redis DB 5、真实 OPA 和 MockCorp 服务；浏览器没有替换 API 响应，外部模型未启用。最终包的既有离职用例仍只写对话、盘点及对应审计，C6 的 67 张表均不变。Python 静态检查与格式检查、JavaScript 语法检查通过。未修改生产源码、配置或上一轮报告；原脚本版本已在 [证据目录](../tmp/assistant-closeout-browser-20261118/original-harness/) 保留，供核对上一轮清单中的脚本哈希。

证据：[旧包首次表单](../tmp/assistant-closeout-browser-20261118/c3-onboarding-b87e4c31/03-first-form.png)、[旧包刷新表单](../tmp/assistant-closeout-browser-20261118/c3-onboarding-b87e4c31/04-reload-form.png)、[最终包刷新气泡](../tmp/assistant-closeout-browser-20261118/c3-onboarding-bc0b383a/04-reload-original.png)、[最终包刷新表单](../tmp/assistant-closeout-browser-20261118/c3-onboarding-bc0b383a/04-reload-form.png)、[最终包网络及实际字段值](../tmp/assistant-closeout-browser-20261118/c3-onboarding-bc0b383a/browser.json)、[模型输入](../tmp/assistant-closeout-browser-20261118/c3-onboarding-bc0b383a/model-inputs.json)、[PG 对比](../tmp/assistant-closeout-browser-20261118/c3-onboarding-bc0b383a/pg-diff.json)、[证据散列](assistant-closeout-browser-onboarding-evidence-2026-11-18.json)。

复跑时按上一轮报告设置专用数据库、Redis 和模型开关，再选择冻结包；旧包对照只运行入职用例并预期失败。

```powershell
$env:CASEFLOW_CLOSEOUT_DIST = 'web-build-final-dist'
.\.venv\Scripts\python.exe -m scripts.verify_integration -p no:cacheprovider -q -rs tests/conversation_closeout_browser.py
```

范围为桌面 Edge、单人入职、一次实际点选及整页刷新。未覆盖生成方案后的用途流转、多轮补充或多人入职。
