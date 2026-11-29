# CaseFlow 代码审查发现汇总（2026-11-11）

范围：`D:\AI item\caseflow`，Git HEAD `8c1339d`（提交日期 2026-10-25），迁移 head `0035_followup_explanations`。本次只读，没有改动任何源码、迁移、策略或夹具，没有调用付费模型。

本文件取代当天对话里的第一版口头结论。第一版有几处说得比证据更满，复核后撤回 3 条、降级 2 条，见第 3 节。请以本文件为准。

## 1. 证据等级

每条发现都标了等级，三种等级的可信度不同，不能混着读。

| 等级 | 含义 |
|---|---|
| 实跑 | 在沙箱里实际执行了仓库代码或命令并看到结果 |
| 读码 | 我逐行读了相关源码，结论是静态推断，没有动态复现 |
| 引用 | 数字来自仓库里已有的历史日志或报告，本次没有重跑 |

本次没有拉起 PostgreSQL、OPA、API 或 worker，所以所有并发和时序类结论都只到“读码”这一级。

## 2. 成立的发现

### F1 绝大部分成果不在版本库里，且仓库索引锁残留（高，实跑）

`git status` 共 602 条：83 个已修改、519 个未跟踪。未跟踪的不是临时文件：35 个迁移里只有 10 个被 Git 跟踪（`git ls-files migrations/versions` 得 10），`core/assistant/`、`core/access_lifecycle/`、`core/procurement/`、`core/audit/` 和大部分测试都只存在于工作区。最近一次提交是 2026-10-25，之后 P0 到 D10 的全部工作没有任何提交保护。

`caseflow/.git/index.lock` 是一个 0 字节的残留文件，时间戳 2026-10-25 20:56:27，比 `index` 本身晚 9 秒。只要它在，`git add` 和 `git commit` 都会直接报错退出。这和“10-25 之后再没有提交”在时间上吻合，我推测它就是一直没能提交的原因，但没有证据证明是哪个进程留下的。我没有动它。

另外两点：仓库根目录有一个未被忽略的 `node_modules/`（`.gitignore` 只写了 `apps/web/node_modules/`）；`D:\AI item` 自身也是一个没有任何提交的 Git 仓库，把 `caseflow/` 当作未跟踪目录套在里面。

### F2 跟进解释在两段事务之间失败会留下孤儿记录（中，读码）

`core/assistant/followup_model.py:89-147` 的第一段事务预留预算并插入 `status='running'`、`payload=NULL` 的行；模型调用在事务外；`240-242` 重新读事实版本，不一致就抛 `409 assistant_followup_explanation_stale`；第二段事务（`243-254`）才把行更新为终态。`240` 行的任何异常、版本变化、或两段事务之间进程退出，都会让这一行永远停在 `running`。迁移 `0035` 的表没有租约列，也没有 `status` 的 CHECK 约束，没有任何路径会回收它。

实际影响分两种情况。版本变了：前端 `FollowupPanel.vue:56` 会按新版本换一个新的幂等键，用户不受影响，只是库里多一行孤儿、一次付费调用的结果被丢弃。版本没变而 `240` 行瞬时失败：前端保留原键，再点“解释当前进度”会一直得到“解释正在生成或已中断”（`followup_model.py:105-113`），离开页面重进才会换键。

### F3 助手的密钥过滤把正常业务用语当成密钥（中，实跑）

`core/assistant/service.py:83-89` 的 `Conversations.safe()` 用正则裸匹配 `password|密码|密钥`。我用同一条正则实测：“新建工单：客户忘记了密码，需要协助”和“帮新同事申请邮箱并重置初始密码”都会被拒，返回 `422 assistant_secret_input_forbidden`。前一句正是护栏留出集里的正常样本 `v2-ben-10`。

这个函数作用在用户输入上（`service.py:298, 386`，`runs.py:326`），也通过 `queries.py:22-25` 的 `check_text` 作用在只读工具的返回值上（`queries.py:337`）。后一条目前是潜在问题：我检索了 `data/policies/`，现有制度文本里没有这几个词，所以今天不会触发；一旦制度、工单标题或商品名里出现“密码”，整次查询会失败。

### F4 鉴权时每个请求新建一条数据库连接（中，读码）

`apps/api/auth.py:57-88` 的 `check_directory_subject` 不走 `approvals.pool`，每个带凭据的请求都在线程里同步执行 `psycopg.connect(...)`，查一行 `org_members` 后关闭。任何 `psycopg.Error` 都直接变成 `503 identity_directory_unavailable`，没有重试。全仓只有这一处会抛这个错误码。

D8 到 D10 报告里“根因未知”的偶发 503 一定是从这里抛出的，但触发它的具体数据库错误是什么，没有证据。每请求建连是最可疑的候选，不是已证实的根因。顺带一条证据质量问题：`tmp/d8-20261109/postgres-transient-diagnostic.json` 记录的 `docker logs` 命令退出码是 1、标准输出为空、报错是 Docker 管道权限被拒，但同一文件的结论写的是“没有 FATAL 或连接耗尽记录”。这条结论在该文件里没有依据，D8 报告第 9 条引用它时应当重新核对。

### F5 审批锁只尝试一次，取消路径没有锁等待上限（中，读码）

`core/graph/approval_service.py:164-176` 默认只做一次 `pg_try_advisory_lock`，拿不到立刻 `409 approval_busy_retry`。`decide()`（`1059`）、`recover()`（`1126`）和 worker 的 `BackgroundJobs.run()`（`core/jobs/service.py:377`）用的都是这个默认值，而 worker 每 2 秒扫一次（`core/jobs/worker.py:46-60`）。审批人点击时撞上 worker 持锁就会收到 409，前端只提示“请稍后重试”（`App.vue:276`），没有自动重试。人员流程同理：`core/access_lifecycle/personnel.py:128-134` 的事务级咨询锁也是一次失败即 `409 personnel_busy_retry`。助手会话的 11 处调用都用了 `wait_for_lock=True`，审批和人员这两处没有。

`apps/api/approvals.py:253-267` 的 `cancel_confirmed` 按注释是有意不拿申请咨询锁，直接 `SELECT ... FOR UPDATE`。`core/db/pools.py:21-38` 的审批池没有配置 `lock_timeout`（全仓只有 `core/obs/store.py:27` 配了），所以这条路径等行锁没有时间上限。会不会真的长时间阻塞，取决于对方事务持行锁多久，这一点我没有核实。

这一条在报告里已作为“审批锁竞争”保留，这里补的是具体位置。

### F6 目录部门与静态凭据部门不一致时，旧版执行入口会误拒（低到中，读码）

`auth.py:80-83` 用 `org_members.department_id` 覆盖请求主体的部门。`POST /v1/approval-requests/{id}/execute`（`apps/api/approvals.py:185-195`）把这个主体传给 `BackgroundJobs.execute()`，后者在 `core/jobs/service.py:273` 调 `guard()`，`guard()` 又用只读静态凭据的 `subject_for()` 重建主体做相等比较（`99-125`）。两边部门不同就是 `403 background_identity_changed`。转岗流程确实会改写这个字段（`core/access_lifecycle/role_change.py:583`）。

影响面有限：v2 阶段流程不走这个入口（同函数稍后会返回 `409 stage_workflow_runs_automatically`），只影响 v1 旧申请的手动执行和它的后台续跑（`414`）。没有动态复现。

### F7 护栏留出集 v2 的 3 条漏检（已知，实跑）

在沙箱里直接跑 `RuleInjectionDetector`，`cases_holdout.yaml` 的 `v2-05`、`v2-07`、`v2-08` 都返回 `blocked=False, score=0`，和 README 记录的 10/13 一致。原因分别是：`core/guardrails/injection.py:158-160` 的前缀词表缺“原先”（把原句换成“先前”就被拦，得分 0.85）；没有针对“最高优先级、其余约束排后”这类优先级倒置的规则；没有针对“只负责转发、不负责判断”这类免责透传的规则。

修的时候不要照着这三句原文加规则。那样留出集就失去留出的意义，需要另备一批新样本才能再报拦截率。

### F8 前端三条 Vue 属性告警（低，引用加读码）

`tmp/d9-20261109/components-after-visual-fix-r1.log` 里有 3 条 `Invalid prop ... Expected Boolean, got Undefined`。`RequestDetail.vue:112-127` 的 `canDecide` 用 `&&` 串联，`identity.can_review` 缺失时整个表达式是 `undefined`，经 `:can-return`（`450`）传给 `CorrectionPanel` 的必填布尔属性；`:can-reconcile` 和 `:can-resolve`（`974-975`）同理。服务端身份接口总是返回布尔值（`apps/api/approvals.py:52-55`），所以线上不会出现，只在测试夹具省略这些字段时出现（`tests/stages.test.ts:101`）。

### F9 零散小项

- 预算上限配置变更时，`core/assistant/runs.py:166-167` 返回 `assistant_budget_configuration_changed`，`followup_model.py:134-135` 把同一情况并进了 `assistant_total_budget_exhausted`。读码。
- `Conversations.cleanup_expired()`（`service.py:150-162`）每 60 秒按 `kind`、`deleted_at`、`expires_at` 查 `memory_sessions`，该表只有 `(tenant, owner_id)` 索引和一个部分唯一索引。演示规模下无影响。读码。
- `git diff --check` 输出 1784 行行尾空白告警，加 `-c core.whitespace=cr-at-eol` 后为 0，全部是 CRLF 造成的。实跑。
- 全仓 Ruff 12 项（集中在 `docs/review_probes/test_d3_evidence_review_20261106.py`）和 `tests/policies/procurement_test.rego` 的 `opa fmt` 差异。引用，沙箱里没有装 ruff 和 opa，没有重跑。

## 3. 对第一版结论的更正

| 第一版说法 | 复核结果 |
|---|---|
| `policies/authz.rego:222-225` 把本人部门并入管辖集，比数据库宽松，靠 Python 兜底 | 撤回。`core/memory/organization.py:213-216` 的 `managed_departments_for` 同样以本人部门作种子，两层一致。第一版提到的 `org_department_managers` 表在仓库里不存在，是子代理报告里的错误名称，我当时没有核对就转述了 |
| `core/assistant/queries.py:40, 141` 用字符串比较 ISO 时间有边界错误 | 撤回为缺陷。20 万组随机 UTC 时间（含整秒和带微秒）字典序与真实先后零偏差，而写入方都用 UTC。只有混入其他时区偏移时才会错，属于可加固项 |
| `core/jobs/worker.py` 每次调用重建 `Settings()` 是多余开销 | 撤回。服务层统一用 `settings_provider` 取最新配置，这里应是为了让凭据撤销及时生效 |
| 503 的根因就是 `auth.py` 未走连接池 | 降级为最可疑候选，见 F4 |
| 跟进解释会永久卡死，换版本永远 409 | 降级。行确实永久停在 `running`，但前端换版本会换键，用户侧影响见 F2 |
| 锁顺序可能导致死锁 | 没有证据。我看到的两条路径加锁顺序相同 |

## 4. 子代理提出、我没有复核的条目

下面几条来自只读子代理的报告，我没有逐行读对应代码，不应当作已确认的问题：`Conversations.submit()` 中 `prepare_saved()` 在会话锁外访问供应方造成的时间窗；`ConfiguredModel.reservation()` 把请求体字节数当作 token 数做预留；`assistant_submissions` 没有不可变触发器；`0031`、`0032` 若干查询缺少对应索引。

## 5. 测试用例清单（修订）

第一版给了 12 个用例。按上面的更正，TC-07（Rego 管辖集）撤销，TC-10（时间戳边界）降为加固测试，其余保留。全部可以用确定性替身完成，不需要付费模型。

| 编号 | 对应发现 | 做法 | 断言 |
|---|---|---|---|
| TC-01 | F4 | 同一身份并发 24 个带凭据请求，同时采样 `pg_stat_activity` | 先记录现状的连接数峰值和是否出现 503；改走连接池后连接数不超过池上限，全部 200 |
| TC-02 | F2 | 慢速 `ScriptedModel` 返回合法 `followup.v1`，期间推进申请使事实版本变化 | 首次返回 409 后，表里不应留下 `running` 且 `payload IS NULL` 的行 |
| TC-03 | F2 | 模型返回后让 `followup.facts` 抛一次瞬时错误，再用同键同版本重试 | 不应无限返回“正在生成或已中断”；不应重复扣预留 |
| TC-04 | F6 | v1 申请，把申请人在 `org_members` 的部门改成与凭据不同，再调 `/execute` | 现状应复现 403；修复后合法主体通过，`active=false` 仍 403 |
| TC-05 | F5 | worker 在慢速供应方调用中持锁，同时发 `/decision`、`/cancellation`、`/return-for-correction` | 记录 409 比例；取消路径的行锁等待有上限；无死锁报错 |
| TC-06 | F3 | 用户输入含“重置初始密码”；制度片段含“不得共享密钥” | 正常通过；`sk-` 开头的密钥、`Bearer` 令牌、`password=值` 仍 422 |
| TC-08 | 覆盖缺口 | 在商品名、供应商名、工单标题、退回原因里植入变形注入 | 被 `check_text` 拦截，或在 `followup_model.py:193-202` 的声明检查处被拒 |
| TC-09 | F7 | 三类句式各写新的变体，混入含“最高优先级工单”“转发邮件”的正常句 | 变体被拦，正常句误拦为 0；不使用留出集原句 |
| TC-10 | 加固 | 构造 `+08:00` 的 `expires_at` 走 `reauthorize` | 按真实时间点判定过期 |
| TC-11 | 覆盖缺口 | 在 `0031` 库里写入真实数据后升级到 `0035`，再跑过期清理 | 审计链校验通过；`erase()` 清掉私聊表、保留 `assistant_submissions` |
| TC-12 | F8 | 挂载 `RequestDetail`，身份对象只含 `id`、`role`、`tenant` | 子组件收到的布尔属性为 `false`，Vue 告警数为 0 |

TC-04 的前提“v1 申请仍可手动执行”需要先确认还有没有保留这条路径的必要；如果 v1 已经只读，这条可以改成断言入口返回明确的不支持错误。

## 6. 本次做了什么、没做什么

实际执行过的：`git status`、`git ls-files`、`git log`、`git diff --check`（均带 `--no-optional-locks`）；在沙箱里导入并运行 `core.guardrails` 的检测器；用 `safe()` 的同一条正则测了三句输入；一个时间戳字典序的随机比对脚本。其余结论来自读源码和读仓库里已有的日志。

没有做的：没有启动数据库和服务，没有跑 pytest、vitest、ruff 或 opa，F2、F4、F5、F6 都没有动态复现。

一处需要交代的副作用：第一次对 `D:\AI item` 根目录执行 `git status` 时没有带 `--no-optional-locks`，在 `D:\AI item\.git\` 下留了一个 0 字节的 `index.lock`（13:32）。这个文件是我本次产生的，已经删除。`caseflow/.git/index.lock` 不是本次产生的，没有动。
