# CaseFlow D10 最终验收报告（2026-11-10）

D10 **通过**。本轮完成隔离演示环境、三条真实页面操作单、文档索引和 AG01—AG18 独立复核。没有修改运行代码、模型输入、协议、候选编译、业务投影、权限或执行路径，因此 D9 的 16 例真实模型结果继续适用于最终代码。本轮新增真实模型调用为 0。

## 判定依据

| 条件 | 结果 | 证据 |
|---|---|---|
| README、双界面说明、契约和 ADR 索引可复现 | 通过 | 本报告列出的 D10 文档与 README 入口 |
| 隔离环境可启动、健康检查、停止和清理 | 通过 | `tmp/p9-live-demo-20261110-115752/ready.json`，停止后 status 为 stopped |
| 三条演示操作单实际执行 | 通过 | 三个 D10 验收目录及 `tmp/p5-browser` 页面证据 |
| 至少一条异常/部分完成流程 | 通过 | `p6-offboarding-blocked-3dfbcf42e9/verification.json` |
| D9 关键证据、16 例结果和模型边界可追溯 | 通过 | `docs/d9-final-*.{md,json}` 与 D10 证据索引 |
| AG01—AG18 有结论 | 通过 | [独立复核矩阵](d10-ag-matrix-2026-11-10.md) |
| 运行代码若被修改则复测真实模型 | 不适用 | D10 仅修改文档与 D10 证据索引，运行路径指纹未发生 D10 改动 |
| MockCorp 未被描述为生产 SaaS | 通过 | [契约复核](d10-contract-audit-2026-11-10.md) |

## 本轮实际执行

三条操作单均通过已有真实页面验收节点执行，配置为 `PLANNING_PROVIDERS=[]`。这验证的是规则降级下的业务闭环和页面证据，不是新的模型质量结论。

1. **采购复用/修订**：`tests/p7_browser_acceptance.py::test_real_page_revision_creates_fresh_approval_and_executes_once`，退出码 0，53.91 秒。父申请被取消，后继申请成功，订单 1 笔，余额 9,994,500 cents。证据见 `tmp/p5-browser/p7-1ffe5db117/verification.json` 及四组页面截图。
2. **高额采购跨界面审批**：`tests/p7_browser_acceptance.py::test_real_p7_pages_low_high_and_unassigned_refund`，退出码 0，150.10 秒。主管首关后没有付款/订单/席位写入，财务独立签字后完成两笔采购；最终 3 笔订单、3 个席位、1 笔退款、余额 8,994,700 cents。worker 日志含 MCP initialize、list_tools 和实际 tool receipt。证据见 `tmp/p5-browser/p7-edc97fe9ed/verification.json`。
3. **人员异常流程**：`tests/p6_browser_acceptance.py::test_real_pages_preserve_handover_effects_when_receiver_leaves`，退出码 0，100.04 秒。交接收据保留 2 笔，接收人通过真实组织 API 失效后，执行阻塞且没有禁用账号、删除成员或停用席位。证据见 `tmp/p5-browser/p6-offboarding-blocked-3dfbcf42e9/verification.json`。

每个节点都由 `scripts.verify_integration` 创建随机自有数据库，执行 head→base→head，最后删除该数据库；未对业务库执行 downgrade。三条节点均使用真实 PostgreSQL、真实 OPA、真实 API/worker 和真实 MockCorp 供应方进程。D10 没有调用付费模型，D9 台账 `tmp/d9-20261109/model-call-budget.json` 保持 267 次、累计预留 USD 0.96776220。

失败、修复和复验记录：第一次运行采购修订节点时未显式覆盖 `.env` 的默认 5432，`verify_integration` 在建库前以退出码 1 报 PostgreSQL connection timeout；没有创建业务库或修改代码。按 P9 约定补充隔离 `DATABASE_URL=...:15432/postgres`、`REDIS_URL=...:16379/0` 后，采购修订、跨界面高额采购和人员异常节点分别以退出码 0 完成。该首失败目录 `tmp/d10-demo-procurement-revision/run.log` 保留，复验目录为 `tmp/d10-demo-procurement-revision-2`。

## D9 证据适用性

D10 没有改动 `core/assistant/model.py`、模型输入/查询指导、观察协议、候选编译、审批服务、worker、业务投影、OPA 策略、迁移或 MockCorp 执行路径。D9 最终源码指纹、模型页面证据和 16/16 适用结论可直接复用。D10 新证据只证明演示可复现、文档边界清晰和当前页面闭环，不扩大 D9 的模型样本或生产准确率含义。

## 当前风险

目录 503、审批锁竞争、全仓静态问题、未知供应方结果和真实 SaaS/SSO/HRIS 未接入仍是风险或边界。模型 16 例不能外推生产准确率或 SLA；`PLANNING_PROVIDERS=[]` 的演示不能宣称真实模型参与。内置浏览器控制在 Windows 上无法安全确认现有窗口 URL，未以手工浏览器操作替代已通过的 Playwright 真实页面验收；这不影响三条终端侧页面节点的实际执行证据。

项目可以宣布 **D0—D10 交付完成**，但不能把 MockCorp 演示或 D9 的有限模型样本宣布为生产 SaaS 上线或生产级模型质量保证。本次不创建 D11。


前端 `npm test -- --run` 通过 176/176，`npm run build` 通过；测试输出仍有既有 Vue prop warning，但没有失败。D10 未修改前端运行代码，因此 warning 作为当前风险保留，不改写为 D10 修复项。
