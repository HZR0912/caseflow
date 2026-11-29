# 采购查证兜底与目录补查去重验证

日期：2026-11-18。本轮处理[进度复核](assistant-conversation-progress-review-2026-11-18.md)中的 C4 与 C1/C5 两个 P3 功能问题。验收口径取自[批准方案](assistant-conversation-plan-2026-11-12.md)的 C1 B、C4 A/B、C5 A/C。未修改原报告、C3 或续办卡片。

## 修改与契约

`core/assistant/runs.py`：采购关键词落空且无候选时，只在本轮尚无空关键词目录观察、且查询额度有余量时补查。已读取的全目录返回零项也算有效观察；有商品时，说明和点选继续取原观察。原授权复核、预算、事件、失败处理保持不变。

`AssistantConversation.vue`：只对当前版本的非过期查证判定采购失败。有 `result.reason` 或顶层 `reason`，且状态未完成或无决定时，才传入 `runFailed=true`。旧查证即使携带顶层原因，也继续沿用原办理单的状态：方案仍有效时提示核对确认，失效时提示对最新轮次重新查证。

`ProcurementAssistant.vue`：失败提示与已有点选项同时显示，人工表单自动展开。正常查证时，可点选项仍优先；点选只填本地草稿，未改变生成、确认或提交逻辑。

## 复现与复验

原始日志在 `tmp/fallback-dedup-20261118/`。实际命令、退出码和 SHA-256 见[验证清单](assistant-fallback-dedup-verification-selections-2026-11-18.json)。`source-scoped.diff` 只包含本任务的三个源码文件、五个改动片段，已反向检查与工作树匹配。同一工作树中出现的并行改动不在该补丁内。

| 验证 | 修改前 | 修改后 |
|---|---|---|
| C4 集成专项 | 2 失败，退出 1。目录有商品、目录零商品均实测 `tool_calls=3`，预期为 2（`c4-red-01.log`）。 | 2 通过，退出 0。观察顺序与模型原查证一致，仅记录两对请求和完成事件；有商品仍给选项，零商品不列商品（`c4-green-02.log`）。 |
| C1/C5 前端专项 | 4 失败、5 通过，退出 1。三条失败在父组件判定，一条失败在有点选时看不到失败提示（`frontend-red-01.log`）。 | 9 通过，退出 0。覆盖两条状态分支、顶层原因、无原因、正常点选和两种旧方案状态（`frontend-green-01.log`）。 |
| 后端定向集成回归 | 未运行 | 13 通过，退出 0。含无既有全目录时的正常补查、额度用光、补查失败及 C1/C5 集成（`c4-green-03.log`）。 |
| 前端定向回归与类型检查 | 未运行 | 6 个测试文件、44 项通过；`vue-tsc --noEmit` 退出 0（`frontend-regression-02.log`、`frontend-typecheck-02.log`）。 |
| Python 静态检查 | 未运行 | 最终 Ruff 检查与格式检查均退出 0（`ruff-check-02.log`、`ruff-format-02.log`）。 |

## 证据边界与未通过项

前端用真实 Vue 父子组件、jsdom 和 API 替身，核对选项按钮与打开的表单同时可用；点选后商品进入草稿，手填用途反映在草稿句子中，全程无写请求。没有跑浏览器、MCP 端到端或全前端构建。

后端使用 `ScriptedModel`、指定的隔离 PostgreSQL、测试启动的 OPA 和 MockCorp；零商品场景只把目录响应替换为 `[]`。验证器每批自建并清理一个临时数据库，不迁移用户原库。使用用户指定的 Redis 配置，未停止容器。真实模型调用为 0。

扩展后端单元批次复验仍为 79 通过、1 失败，退出 1（`backend-unit-02.log`）。原因码覆盖用例检出 `routing.py` 与 `service.py` 中的 `assistant_routing_choice_mismatch`、`assistant_routing_choice_requires_clarification`、`assistant_routing_choice_requires_first_turn` 尚未归类。本轮未新增原因码，未改 C3，也未排除该测试。仓库未配置独立的 Python 类型检查和前端 Lint。
