# D10 演示环境与三条操作单（2026-11-10）

所有操作仅限隔离验证环境和 MockCorp 合成数据。不要使用真实企业账号、支付、审批、订单、通知或第三方 SaaS。

## 环境启动、健康检查和停止

在仓库根目录 PowerShell 执行：

```powershell
Set-Location 'D:\AI item\caseflow'
uv sync --frozen --extra dev
docker start caseflow-p8-verify-pg-20261103 caseflow-p8-verify-redis-20261103
uv run python -m scripts.p9_demo_session start
uv run python -m scripts.p9_demo_session status
```

readiness 返回 `status=ready`、`supervisor_running=true`、`api_reachable=true` 后，使用返回的 `url` 打开前端。当前演示默认 `PLANNING_PROVIDERS=[]`，属于规则降级演示；真实模型需通过 `.env` 的 `PLANNING_PROVIDERS` 显式配置，不能把规则结果写成模型结果。

> 2026-11-12 补记：上一句描述的是 D10 当时的行为。现在 `start` 按 `.env` 的办事助手模型配置启动，模型就绪时查证为真实计费调用；要复现 D10 的规则降级演示，用 `uv run python -m scripts.p9_demo_session start --no-model`。下文三条操作单的前置条件 `PLANNING_PROVIDERS=[]` 对应 `--no-model`。详见 `docs/ui-r6-verification-2026-11-12.md`。

健康检查：

```powershell
Invoke-RestMethod http://127.0.0.1:<port>/healthz
uv run alembic current
Get-Process -Id <api_pid>,<worker_pid>
Get-Content <session_dir>\session.log -Tail 80
```

停止与自有资源清理：

```powershell
uv run python -m scripts.p9_demo_session stop
uv run python -m scripts.p9_demo_session status
```

脚本只请求结束本次会话，并由 `scripts.verify_integration` 删除本次随机 `caseflow_verify_*` 数据库。不能执行演示数据库 `downgrade base`，不能删除其他项目的容器、数据库、证据或进程。2026-11-10 实际会话目录为 `tmp/p9-live-demo-20261110-115752`，最终 status 为 `stopped`；日志和截图目录由 readiness 记录。

## 操作单一：复用许可并修改采购方案

前置条件：隔离 PostgreSQL/Redis、OPA、Node/Playwright、MockCorp 页面验收依赖可用，`PLANNING_PROVIDERS=[]`。身份使用 `emp` 提交、`lead` 审批。输入自然语言采购目标，助手或规则查证目录、许可和报价，选择可复用许可后修改数量或用途。页面必须显示旧方案失效并生成新方案，用户明确确认后才进入审批。

实际复核命令：

```powershell
$env:DATABASE_URL='postgresql://caseflow_verify:isolated_verify_only@127.0.0.1:15432/postgres'
$env:REDIS_URL='redis://127.0.0.1:16379/0'
$env:PLANNING_PROVIDERS='[]'
uv run python -m scripts.verify_integration tests/p7_browser_acceptance.py::test_real_page_revision_creates_fresh_approval_and_executes_once -q --tb=short --junitxml=tmp/d10-demo-procurement-revision-2/results.xml
```

核验：`tmp/p5-browser/p7-1ffe5db117/verification.json` 显示父申请 cancelled、后继申请 succeeded、订单 1 笔、余额 9,994,500 cents；对应页面截图在 `00-p7-submit-emp`、`01-p7-approve-lead`、`02-p7-revise-emp`、`03-p7-approve-lead`。API、PG、OPA、worker 和供应方日志分别是同目录的 `api.log`、隔离测试库输出、OPA 进程由 fixture 启动并回收、`worker.log` 和 `supplier.log`。失败时旧确认或旧报价必须被拒绝，不得产生第二次付款。

## 操作单二：高额采购跨界面审批

前置条件：使用 `hr` 提交高额沙箱席位，`lead` 完成业务关口，`finance` 完成独立财务关口。主管通过后立即检查订单、付款、席位仍为零，再切换财务身份完成第二关，等待 worker 执行并回到助手/工作台查看订单、席位、ledger、余额和 receipt。

实际复核命令：

```powershell
uv run python -m scripts.verify_integration tests/p7_browser_acceptance.py::test_real_p7_pages_low_high_and_unassigned_refund -q --tb=short --junitxml=tmp/d10-demo-procurement-high/results.xml
```

核验：`tmp/p5-browser/p7-edc97fe9ed/verification.json` 显示低额 5,500 cents、高额 999,800 cents 的成功状态，最终 3 个订单、3 个席位、1 笔退款、余额 8,994,700 cents；`worker.log` 和 `worker-restarted.log` 含 MCP initialize/list_tools/call_tool receipt。财务和主管使用独立身份，不能用同一浏览器视图切换代替独立签字。失败时主管首关后必须保持零付款、零订单、零席位。

## 操作单三：人员业务澄清、盘点和批准后的异常结果

前置条件：使用 `emp` 发起离职，`hr` 确认可信人员并安排接收人，`peer` 接收，`lead` 审核，`security` 完成安全关口。完成交接后通过真实组织 API 将接收人置为 inactive，再观察 worker 的部分完成/阻塞结果。

实际复核命令：

```powershell
uv run python -m scripts.verify_integration tests/p6_browser_acceptance.py::test_real_pages_preserve_handover_effects_when_receiver_leaves -q --tb=short --junitxml=tmp/d10-demo-personnel-blocked/results.xml
```

核验：`tmp/p5-browser/p6-offboarding-blocked-3dfbcf42e9/verification.json` 显示保留 2 笔交接收据、forbidden effects=0；页面截图在 `p6-00-submit-emp` 至 `p6-07-observe-emp`，API/worker 日志在同目录。失败时受保护资源或无效接收人保持 blocked/partial_complete，不能显示“已完成”，也不能猜选接收人。

## 证据、截图和日志

三条操作单的验收输出、JUnit XML、页面 PNG、browser.json、API/worker/supplier 日志和最终指纹见 [D10 证据索引](d10-evidence-index-2026-11-10.json)。命令、端口、迁移 head 和配置摘要见 [D10 命令索引](d10-command-index-2026-11-10.json)。原始 D9 证据仍按原路径保留。

## 2026-11 补记：从起始页进入

以下操作补充 11 月 10 日的演示，不改动上面三条演示的历史结果。模型可用时，在起始页输入「采购超过多少钱需要财务复核」，在结果中找到《软件采购与席位管理办法》的金额分级条款，点该条的「查看原文段落」核对出处；此路径不提交申请。也可以手选业务：打开已有办理会话，查看顶部本人未办完的申请；出现「接着办剩余部分」时核对已保留事项，再生成办理单。结果未知时先去原申请核对。未配置模型时从业务选择进入，对话中的状态与追问由服务端模板提供；制度摘录没有综合解答。真实模型小样本的授权与运行状态见 [C8 记录](c8-verification-2026-11-18.md)。

2026-11-18 后续补记：一次说两件事时，先点要办的那件；页面要求重述时，单独写明对应的人员和条件。若顶部提示「已退回补正，暂时无法核验续办来源」，从「去原申请核对」进入，不要再次退回。真实模型测试只运行冻结批次，不用演示账号复放，也不确认或提交。结果见 [C8 测试记录](c8-paid-verification-2026-11-18.md)和[总验收](assistant-conversation-closeout-2026-11-18.md)。

