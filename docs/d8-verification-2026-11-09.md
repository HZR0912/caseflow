# D8 办理跟进、异常反馈与会话恢复验收（2026-11-09）

当前结论：D8 通过，具备进入 D9“真实模型评测与跨界面业务验收”的条件。本次未启动 D9。全部业务验收限于独立 `caseflow_verify_*` 数据库与 MockCorp，没有操作真实企业订单、支付、账号或通知。原执行器和业务状态系统继续复用。

最终页面整组为 9 passed / 1 failed，失败是恢复期间的真实 `identity_directory_unavailable` 503，原件保留。随后先通过零收费未知恢复与自然过期页面 2/2，再通过受影响真实模型未知恢复 1/1；这些均对应同一最终运行源码，不声称十例整组一次全绿。底层间歇连接原因尚未证实修复，列为运行限制。

## 事实来源与恢复契约

跟进复用 `workflow_events`、`personnel_events`、D2 会话与提交证明、D7 统一业务投影以及原 BackgroundJobs/worker。新增表只存加密的私有解释和解释请求幂等记录，不承担业务状态。原申请、审批快照、P7 原键对账和 P8 后继/保留效果继续由原接口维护。

事件 ID 为 `kind:request_id:durable_id`，以数据库持久 ID 排序，同时间事件也有确定顺序。原事件唯一键拒绝重复写入；人员事件增加申请级事务锁，串行分配并提交游标边界。前端按事件 ID 去重，只允许一个增量读取在途。事件用于办理记录，当前状态每次从业务投影重新读取，迟到事件不改变当前状态。

加密游标绑定租户、会话所有者、会话、申请类型/编号及当前 scope 摘要，保存最后 ID 与 event_key 摘要 anchor，24 小时有效。跨申请、会话、身份、组织范围、损坏、过期或 anchor 失效返回明确 `assistant_followup_resync_required`；页面清空旧记录后重新同步。刷新和重启不依赖前端缓存，关闭页面期间的事件可从原持久记录补读。

每次 GET、动作准入及解释请求重新检查身份、D2 私有会话状态、会话提交关联与原对象权限。读取事件后再复核一次；模型生成后也重查权限与事实版本。页面切换身份、权限或对象时清空内容和动作，旧请求通过 generation 检查拒绝回填。申请人删除或过期的私聊不通过业务链接复活；审批人只读取原批准快照及业务摘要，不能进入他人的私有跟进接口。

当前进度区分等待他人、等待生效、执行中、已购未分配、部分完成、结果未知、补偿处理中、人工结案与业务成功。审批通过、预演、确认付款和逐人交付分开呈现。取消、过期及结案不删除原订单、席位、授权、ledger 或 receipt；没有创建人工任务或通知时不宣称已创建。

动作 token 有效期 5 分钟，绑定 scope、申请及当前事实版本。动作仅进入原办理页面，点击时重新鉴权和比较版本；没有新增退款、重试、接收、审批或其他业务写 dispatcher。补正保持原方案明确确认、原审批和原幂等契约，零元后继同样经过必要关口。

## 模型及费用边界

只有用户点击“解释当前进度”才调用独立 `followup.v1` 协议。后台轮询、事件重放、worker、对账和到期执行不调用收费模型。模型只能读取当前授权的受控业务投影，输出解释和有限入口建议；状态、事实版本、已交付/剩余数量及动作都严格核对。非 stop、非法 schema、错误事实或无依据的完成/通知宣称均显示解释不可用，不改业务。

D8 统一台账为 `tmp/d8-20261109/model-call-budget.json`，累计上限 USD 0.30、应用单轮 USD 0.06，无任务调用次数上限。调用前文件锁预留、原子替换、重启续算与失败请求预留保留；应用数据库仍有内部累计和单轮限制。预留、usage 估算和供应商账单分别记录，未取得的账单记 null。没有借用 D3—D7 余额。

## 失败与修复记录

历史失败原件保留于 `tmp/d8-20261109`，不得将中断组算作整组通过。

1. 页面夹具最初向助手提交无使用人的采购；原助手合法拒绝，页面等待 proposal 超时。改为完整使用人输入，在真实 worker 首个席位 receipt 持久化后停止，生成实际部分交付。
2. 停点误写 `seat_1`，原计划实际为 `bind_1_1`，worker 正常交付导致等待标记超时。按原计划步骤修正故障夹具。
3. 旧采购脚本的 `cancel` 分支只打开详情，没有发出取消。改为原申请页面填写取消原因并点击原取消按钮，断言真实 `/cancellation` 响应；没有修改业务权限或执行器。
4. 后继详情的总额位于 `snapshot.procurement.total_cents`；修正测试对旧响应形状的误读。双标签后会话版本按提交前真实版本加唯一新消息核验，避免硬编码版本。
5. 审批过期夹具只改申请过期时间，原任务仍按原关口到期时间等待。受控时间调整同时作用于待审批关口和等待 job，由原 worker 形成 expired 事实。
6. 首批两个真实模型响应被拒绝，仅记录 ValueError，未计通过。增加分项拒绝诊断与受控公开输出审计；定向原业务重现 `quantity_mismatch`，模型把已知剩余数量置 null。服务端显式提供 `verified_counts` 并要求逐项引用，严格数量拒绝条件保留。修复后确定性与真实模型结果见最终清单。
7. 静态命令曾错误地用 Python 执行 vue-tsc JS；改用 Node 后类型检查通过。OPA 首次命令未解析到 Windows 可执行路径，改用实际绝对路径后 73/73 通过。以上为命令启动问题，原记录保留。
8. 收尾新增自然过期最小复现。初探针在发卡后修改 expires_at，因版本本身变化而通过，不能证明自然到期边界；修正为先设置短期限、发卡、真实等待 2.2 秒且不运行 worker，稳定得到不正确的 200。根因是跟进分类遗漏原接口计算的 expired。加入该事实分类后，旧卡事实版本失效返回 409，成功、未知及已发生效果保留。API 22/22、分类 13/13、自然过期真实页面均复验通过。没有将当前申请数据库状态强改为终态。
9. 最终页面整组的真实模型未知例，模型解释和原键准入均成功，后续 GET 返回 `identity_directory_unavailable`。最后诊断仍为 running：原订单已核对 succeeded、下一绑定步骤未知、只有一笔订单和付款，没有冒充完成。PostgreSQL 对应时间日志没有 FATAL/连接耗尽，只有清理时客户端 EOF，不能据此确定底层原因。测试 API 增加仅记录异常类型和 SQLSTATE 的诊断，维持原异常及拒绝行为；没有给 503 放行或静默重试。低成本未知恢复与自然过期页面 2/2 后，真实模型未知路径重新完成至实际终态 1/1。失败目录 `tmp/p5-browser/p7-01424d8884`、`pages-closeout.log`、`postgres-transient-diagnostic.json` 保留。
10. 补充模型关闭下的 grant/receipt 导出时，审计查询错误地假设 execution_runs 有 tenant 列，原 P6 业务断言已通过但导出失败。按原表结构关联 approval_requests 过滤租户后，`expiry-business-final` 1/1 通过；未修改原业务。证据组装脚本的输入识别和输出文件自读取两次错误也单列于 `assembly-diagnostics.json`，不属于业务或模型成功证据。

## 最终结果与证据

机器清单为 `docs/d8-verification-selections-2026-11-09.json`，逐项矩阵为 `docs/d8-acceptance-matrix-2026-11-09.md`，完整证据索引为 `tmp/d8-20261109/evidence-index.json`。以下文件路径相对于项目根目录。

### 变更和兼容边界

按任务开始时 baseline 文件内容比较，共 18 个源码/测试/脚本文件发生变化，其中 14 个新增、4 个修改已有成果。Git 原先未跟踪的文件同样按内容保护，不能以 git diff 或 HEAD 代替工作区审计。完整列表、基线和最终 hash、tracked/untracked 状态见 `changed-source.json` 与 `source-git-ownership.json`。

新增核心为 `core/assistant/followup.py`、`followup_model.py`、`apps/web/src/FollowupPanel.vue` 及迁移 `0035_assistant_followup_explanations.py`。既有修改为 `apps/api/assistant.py` 的三类跟进 API、`AssistantConversation.vue` 的挂载、`core/assistant/service.py` 的删除擦除和 `core/access_lifecycle/personnel.py` 的事件事务序列化。新增 D8 预算、验证、页面脚本和测试。不修改共享模型协议/方案编译，不新增执行器、退款/重试 dispatcher 或 OPA 授权规则。

接口为 `GET /v1/assistant/conversations/{sid}/followup/{kind}/{rid}`，支持 cursor/limit；`POST .../actions/{action}` 核验 token 后返回原页面入口；`POST .../explanations` 要求 Idempotency-Key 和当前 fact_version。解释 schema 为 `followup.v1`，与 D3–D6 的方案协议独立。迁移 head 实测为 `0035_followup_explanations`，各隔离验证批次执行 head→base→head。新增表只存私有解释/幂等缓存，不存业务状态。

### 实际命令与回归

完整 argv、开始结束时间、退出码、配置摘要、前后源码 hash 和失败记录见 `tmp/d8-20261109/command-index.json`。数据库命令全部经 `scripts.verify_integration` 创建本次自有库；没有降级演示或业务库。

| 证据名 | 选择及结果 | 退出码与适用性 |
|---|---|---|
| api-closeout | D8 replay/权限/游标/自然过期/解释失败和迟到响应：22 passed | 0；最终运行源码 |
| pages-closeout | 真实 Edge、API/PG/OPA/worker/MockCorp 页面：9 passed, 1 failed | 1；只引用九个成功场景，失败保留 |
| recovery-diagnostic-closeout | 零收费未知原键恢复、自然过期真实页：2 passed | 0；最终运行源码 |
| model-recovery-closeout | 真实模型未知解释、原入口、原键恢复和唯一效果：1 passed | 0；最终运行源码 |
| expiry-business-final | 模型关闭的原 P6 到期与 grant/receipt 审计：1 passed | 0；最终运行源码；与 P6 回归覆盖重叠，不累计唯一数 |
| regression-assistant-r1 | D2/D3/D4/D5/D6/D7：91 passed, 1 warning | 0；组内曾有人员事件及新跟进模块修改，不宣称全组同源码 |
| personnel-regression-final | D6 人员/业务及 P8 交接值、跟进、入职/采购后继：23 passed | 0；覆盖人员事件改动后的相关范围 |
| regression-original-r1 | P7 recovery、P8 paid continuation/controls、P6 expiry/races、background：57 passed | 0；原执行/到期/对账/补正模块未变 |
| units-closeout | Python 非 integration：745 passed | 0；最终运行源码；后续仅新增 integration 审计用例 |
| frontend-final | Vitest：176 passed / 27 files | 0；此后前端文件逐个 hash 未变 |
| types-final-r2 / build-final | Node vue-tsc / Vite production build | 均 0；最终前端同内容，dist 独立指纹 |
| lint-final-complete / format-final-complete | 最终 14 个相关 Python 文件 Ruff 检查与格式 | 均 0 |
| opa-final-r2 | 实际 OPA 73/73 | 0；二进制 `C:/Users/PC/AppData/Local/Programs/opa/opa.exe` |
| budget-diagnostic | 独立台账并发进程/线程、原子预留、重启、失败保留等：15 passed | 0；未发生收费调用 |
| lint-full | 全仓 Ruff | 1；仅历史 `docs/review_probes/test_d3_evidence_review_20261106.py` 的 12 项，未删断言或扩范围修改 |

收尾的 `git diff --check` 返回非零，直接子进程退出码为 2，首次组合 shell 为 1，报告既有 tracked 修改的 CRLF/行尾空白，日志为 `git-diff-check-existing.log`；这些路径不包含本次 18 项源码改动，本次改动在当前工作区均为 untracked，已另外逐行扫描且无行尾空白。没有顺手重排旧文件，不能将该全仓检查写为通过。

D2/D3/D4/D5/D7 的既有路径没有调用新跟进解释模块；D6 受人员事件提交锁影响的范围已由最终 23 项补跑。P7/P8/P6/worker 原实现未变化，57 项证据继续适用。每组实际前后及距最终版本的文件差异都在命令索引，重叠测试不重复计数。没有因新增报告、预算审计或只读诊断测试而重复历史收费样本，也未执行 D9 的 16 例完整评测。

### 页面和实际业务核验

页面选择见 `browser-index.json`，失败和被替代的运行见 `browser-history-index.json`。各根目录包含 desktop/mobile、脱敏 network-and-result、stdout/stderr、API/worker/供应方日志和最终 last-state 诊断；HTTP 状态不是成功判据。

| 场景 | 最终证据根 | 实际结果 |
|---|---|---|
| 未知结果，确定性 | `tmp/p5-browser/p7-89c7373a5c` | 真实供应方接单后丢失 MCP 响应；原键核对，1 订单/1 付款/1 席位 |
| 未知结果，真实模型 | `tmp/p5-browser/p7-68fd46b863` | 模型解释、入口与实际恢复均完成；2 条非 dry-run receipt，purchase ledger 仅 1 条，余额 9,994,500 分 |
| 部分交付，确定性 | `tmp/p5-browser/p7-67b150dd99` | 原订单与付款保留，后继仅交付剩余 2 席 |
| 部分交付，真实模型 | `tmp/p5-browser/p7-68cd60f6ad` | 原申请 `a5a106eb-2641-5cc5-a47d-4c67a8a918b9`；后继 `9eda3a18-17ad-5e27-aca3-74422ca1fafd` 成功 |
| API/worker 重启、双标签 | `tmp/p5-browser/p7-2ea8e2c8db` | API/worker PID 从 115396/107932 换为 116684/96548；同消息版本、同 confirmation、同申请、唯一业务效果 |
| 取消 / 审批过期 | `tmp/p5-browser/p7-f2bbdef05c` / `p7-17b178ce7c` | 旧动作被拒绝；原摘要保留，没有创建订单或通知 |
| 自然到期，worker 未扫描 | `tmp/p5-browser/p7-90168e0e35` | 真实等待后旧卡 409；原状态仍 awaiting_approval，明确期限已到，没有伪造 expired 终态 |
| 私聊删除 / 过期 | `tmp/p5-browser/p7-372f6d8c1c` / `p7-07605457c3` | 私有跟进消失；审批人仍可读原授权业务摘要，不能访问私人会话 |
| 实际撤权、迟到响应 | `tmp/p5-browser/p7-3afd121cf2` | 真实组织 PUT 停用成员；已捕获的原 200 响应延后传回，hash 一致；页面不恢复内容，直接 API 403 |

部分交付模型例原购买两种商品，共付款 1,005,300 分，已交付 1 席。用户通过模型关联的合法入口进入原取消/退回/补正；新方案为 0 分剩余交付，仍明确确认并经主管、财务两关。最终保持原 2 订单、3 条原收据和原已交付席位，后继新增 2 条席位收据，共 3 席，purchase ledger 仍 2 条，余额始终 8,994,700 分。没有新增购买、重复支付或重新创建账号；4 个账号来自隔离夹具。原申请最终 cancelled，后继 succeeded，关联和原收据逐项在 verification.json 与 revision_scope 内核对。

模型关闭到期证据为 `model-off-expiry-business.json`：原入职申请 `26572140-45d7-5395-9354-a91ae333a91c`、grant 1/version 1→expired；原 P6 后续执行 `0596e804-c079-5a2f-b492-dc89e11088d2` succeeded。原账号、邮箱和入职收据保留，实际 `code.revoke_member` receipt 只有 1 条，未撤永久成员。该例明确使用原 P6 缩短期限夹具和真实 MCP 执行，模型配置关闭、provider 为空。

未知结果故障发生在真实 MCP 供应方事务提交后、响应送达前，marker 和供应方 receipt 均保留。没有只修改 UI，也没有把查询失败当成付款失败。部分交付停点是原 worker 写入首席收据后停止；审批/会话期限测试明确缩短测试库时间。撤权场景仅延后真实原响应，不替换响应正文或伪造成功。页面、API HTTP、ASGI 集成与 MCP 证据分别归类；只有 worker 日志中的 initialize/list_tools/call_tool 记录计作 MCP。

### 真实模型、视觉和费用

最终适用的两个真实模型跟进输出均为 mode=model、schema=followup.v1、protocol=validated、finish_reason=stop，有非零 input/output usage、当前 fact_version、受控事实来源和 next_action→原入口的关联。未知例选择 reconcile，部分交付例选择 review_remaining；用户点击后继续原合法业务流程。页面上实际呈现了解释；专门保留 explanation-desktop/mobile.png，避免离开再进入后只拍到已清空解释的画面。后端替身、结构化方案创建和 ScriptedModel 仅作为确定性证据，不计作真实模型通过。共享 D3–D6 模型协议和编译器未改，未无理由重复其收费路径。

16 张最终桌面/390px 移动截图已经通过 view_image 实际查看，长图另用 System.Drawing 裁图复核。未知与部分完成的状态、订单/金额、真实解释和动作可读；取消、到期、私聊消失与撤权页面无观察到的横向溢出或敏感内容回填。文件与观察记录见 `visual-review.json`。D7 原生按钮、角色外壳和业务摘要组件继续复用，未修改键盘事件或角色权限。

D8 独立台账累计 8 次真实模型调用，保守预留 USD **0.02543670 / 0.30**，剩余 **0.27456330**；usage 估算 **0.0057648**，供应商账单未取得，记 null。最大单次预留 USD 0.00347160，小于单轮 0.06。失败、诊断和失败批中已取得的真实响应均保留，不清零。最终通过后已停止额外调用。台账与逐次记录为 `model-call-budget.json`、`model-call-budget.attempts/`；计算汇总见 `budget-summary.json`。费用授权仅用于本次隔离验收，不设置生产自动收费任务。

### 工作区、清理与限制

Git HEAD 为 `8c1339d1a0f7e08d51340d28680e9dde09d3411a`。最终源码/测试内容指纹为 `644f765ee6aa5687a13c118dddee12345ffba75d5a2609bfd4c0ba8795dc6da7`，最终运行文件指纹为 `5e64f13102b389173e1222d58bc3ec739e7a249dcd074240326f0280b9e22a3b`。`baseline-source.json`、`final-source.json`、`final-runtime.json`、`final-status.txt` 同时覆盖 tracked/untracked 内容；配置仅保存 .env 和生效覆写来源的 hash，构建产物逐个 hash 另存 `build-fingerprint.json`，不能仅凭 HEAD 复现。

`owned-database-audit.json` 仅从本次日志提取并查询 27 个自有验证库，残留为空；没有对其他库执行删除。`sensitive-data-audit.json` 核对证据文本未出现当前配置的密钥原值；记录只有受控模型公开输出，没有隐藏推理。历史报告、原失败、原权限拒绝和静态问题均保留。

明确限制为：未取得供应商最终账单；全仓历史 lint 12 项仍在；本次曾出现的目录连接 503 及既有页面时序间歇风险，未被宣称永久修复。当前必需场景已有最终相关实现上的成功业务证据，没有待用户代跑的 D8 验收。D9 可进入，但本次没有启动。
