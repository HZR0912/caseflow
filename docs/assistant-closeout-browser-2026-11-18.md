# 办事助手独立页面验收（2026-11-18）

结论：C3 双业务点选到离职交接草稿、C6 已退回但来源无法核验的页面指引，均在 Edge `157.0.4341.60` 的真实页面中通过。最终 [运行日志](../tmp/assistant-closeout-browser-20261118/browser-02.log) 为 `2 passed in 39.67s`，隔离库已由验证入口清理。两条用例均未产生业务写入；C3 的对话、查证快照和盘点审计有预期持久化。生产源码、全局配置和旧证据未改动。

## C3：原句、实际点选、查证范围

用 `hr` 在起始页发送「请为 Trusted emp 现在办理离职，同时2027-03-01 给 Trusted peer 办入职使用 other-repo 仓库」。页面同时给出「离职交接」与「入职资源」，初始路由模型调用数为 0。浏览器实际点击「离职交接」，逐字比较「我」气泡中的文本与输入原句，相等。真实网络响应显示：本轮保存仍提交完整原句并携带原 `routing_key`，未触发业务冲突提示。

查证状态为 `completed`，页面显示「模型替身验证」与「离职交接建议 · 人员 emp」。三次 `ScriptedModel` 输入均只有「请为 Trusted emp 现在办理离职」，两次查证工具依次是 `people` 和 `personnel_context`，人员查询仅返回 `emp`。草稿的 `request.text` 等于离职分句，目标为 `emp`，生效时间落在实际查证窗口，未吸收 `2027-03-01` 或 `other-repo`。页面建议 `peer` 接收 `emp` 的两项资源；这个接收人来自 `emp` 的真实盘点候选，由 D6 既有脚本选中，未作为入职对象查询。页面显示可采用建议，但办理单仍显示「尚无当前可确认方案」，未点击生成方案。

浏览器仅发送四个非 GET：路由、创建会话、保存本轮、运行查证，均为 HTTP 200。以夹具准备完成为基线，比较隔离 PG 的 67 张 `public` 表完整行摘要。仅 `memory_sessions`、`assistant_routings`、`assistant_turns`、`assistant_runs` 各增加 1 行，`assistant_events` 增加 9 行，`asset_inventory_snapshots` 增加 1 行；`audit_events` 仅追加 `inventory.started` 和 `inventory.observed`，均关联页面草稿同一完整盘点，旧审计行不变。审批、人员申请、任务、方案、确认、提交、入职批次及 MockCorp 状态、收据、操作日志均不变。

证据：[两个选项](../tmp/assistant-closeout-browser-20261118/c3-e7c16a6b/01-two-choices.png)、[气泡原句](../tmp/assistant-closeout-browser-20261118/c3-e7c16a6b/02-visible-original.png)、[人员草稿与未生成办理单](../tmp/assistant-closeout-browser-20261118/c3-e7c16a6b/04-draft-not-submitted.png)、[网络与页面文本](../tmp/assistant-closeout-browser-20261118/c3-e7c16a6b/browser.json)、[模型输入](../tmp/assistant-closeout-browser-20261118/c3-e7c16a6b/model-inputs.json)、[PG 前后对比](../tmp/assistant-closeout-browser-20261118/c3-e7c16a6b/pg-diff.json)。

## C6：已退回但不可核验

复用 P8 入职夹具，以既有 API 提交、执行部分流程并退回补正，然后仅在隔离库内错配该补正的来源版本。此处的 SQL 是负例造数，完成后才采集网页访问基线。页面访问和后续跳转均使用原 API 响应，未替换来源核验逻辑或网络响应。

以申请人 `emp` 打开入职会话。真实 `/unfinished` 返回 `returned_unverified`，无 `correction_id`、无 `retained_count`。页面显示「已退回补正，暂时无法核验续办来源」，不提示再次退回，也无「接着办剩余部分」按钮。点击「去原申请核对」后，原申请详情 GET 返回 200，展示「申请内容」，原申请仍为 `cancelled`。浏览器记录的 19 个 `/v1/` 响应均为 GET 200；打开卡片至进入原申请期间，67 张表的行数与行内容摘要全部相同。

证据：[只读指引](../tmp/assistant-closeout-browser-20261118/c6-33ed06fc/01-return-guidance.png)、[点击后的原申请](../tmp/assistant-closeout-browser-20261118/c6-33ed06fc/02-original-request.png)、[网络与页面文本](../tmp/assistant-closeout-browser-20261118/c6-33ed06fc/browser.json)、[PG 前后对比](../tmp/assistant-closeout-browser-20261118/c6-33ed06fc/pg-diff.json)。

## 复跑与范围

使用用户确认的 `web-build-01`，只读复制到本轮证据目录。复制件的 HTML、JS、CSS 与独立 Vite 构建逐文件 SHA-256 一致。原 `/approvals` 与 `/v1/` 路由经本地 Uvicorn 对 Edge 提供 HTTP；复用 D3 `ScriptedModel`、D6 盘点及 P8 补正夹具，OPA 为本机真实进程，MockCorp 走原 ASGI 服务并持久化到真实 PG。本轮 Redis 使用指定的 DB 5。`ASSISTANT_MODEL_ENABLED=false`、`PLANNING_PROVIDERS=[]`；C3 使用显式模型替身，C6 未用模型，页面未观察到外部请求，未调用付费模型或真实外部供应方。

全部 integration 经 `scripts.verify_integration`。设置指定的 `DATABASE_URL`、`REDIS_URL` 及上述模型开关后，从仓库根目录用项目 Python 执行：

```powershell
.\.venv\Scripts\python.exe -m scripts.verify_integration -p no:cacheprovider -q -rs tests/conversation_closeout_browser.py
```

原 [C3/C6 夹具探针](../tmp/assistant-closeout-browser-20261118/fixture-probe.log) 为 2 项通过，仅用于确认夹具可用。首轮 [页面日志](../tmp/assistant-closeout-browser-20261118/browser-01.log) 保留：C3 的浏览器断言通过，但数据库断言起初未列入盘点审计；最终复跑逐条核对审计动作、盘点 ID 与既有行指纹，未直接放开审计表。前端类型检查、独立构建、Python 静态检查和 JavaScript 语法检查通过。文件散列见 [证据清单](assistant-closeout-browser-evidence-2026-11-18.json)，`tmp/` 下的证据按仓库约定留在本机。

本轮只验了桌面 Edge 的这两条路径。未点选 C3 的入职分支，未采用、确认或提交离职草稿；C6 未覆盖采购和人员的 `returned_unverified` 页面，未执行退回、续办或回滚。
