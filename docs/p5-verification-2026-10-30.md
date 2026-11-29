# P5 入职业务实测报告

日期：2026-10-30，Asia/Shanghai。范围：当前完整工作区的 P5 增量。
保留原有未提交的 P0–P4、预演和 CI 成果；没有部署、真实 SaaS 写入或付费采购。

后续 P6 准入复核新增了供应方提交后崩溃、再取消/过期的专项场景，发现并修复了
收据已对账但人员映射/到期台账未补齐的问题。后续修复与最终准入结论以
[p5-p6-review-and-repair-2026-10-30.md](p5-p6-review-and-repair-2026-10-30.md) 为准；
本文以下数字为原验收批次记录，不包含该次新增测试。

## 当前结论

**P5 本地持久 MockCorp 范围的业务闭环验收通过。** 自然语言/表单、员工自助与代办、
可信 HR/模板、普通/高危关口、自动 MCP 办理、未来生效等待、到期台账及收据限定的
独立回滚均已接通。真实页面完成成功、故障及代办三场景，成功场景包含 API/worker
强杀重启。契约见 `p5-onboarding-contract.md`，关键决定见 ADR-0029。

最终后端为 **538 非集成 + 390 集成 = 928 passed**；另有真实页面 3 项、OPA 51 项、
前端 70 项及构建/静态检查通过。集成按四个独立库分批运行，并非单条命令全套运行；
逐项并集核对无遗漏、重复、失败、错误、skip 或 xfail。全部本轮验证库已清理。
此结论不代表真实 SaaS、P6/P7 或整条发布 CI 已验收；具体未测边界及旧演示/W11
适配缺口保留在本文末尾。

## 实际改动

| 文件 | 本轮作用 |
| --- | --- |
| `migrations/versions/0019_onboarding_business.py` | 新 HR 记录、岗位模板及临时授权来源/到期台账，不改旧迁移 |
| `core/graph/requests.py`、`onboarding.py`、`workflow.py` | 通用 envelope 与严格入职 facts 解耦，保留旧序列化/计划依赖，新可信 P5 模板分阶段 |
| `core/graph/onboarding_p5.py` | HR/人员/组织/模板解析、版本冻结与当前复核、正式收据证明的账号映射和到期记录 |
| `apps/api/onboarding.py`、`main.py`、`approvals.py` | 有范围的人事/模板管理、可信预演/提交、独立回滚准备 API |
| `core/graph/stages.py`、`approval_service.py` | 主管普通关口、安全高危关口、持久生效等待、目标本人进度读取、受益人排除 |
| `core/graph/onboarding_rollback.py` | 从停止的 P5 申请与本次创建收据准备独立 P4 盘点/回滚，不复用正向授权 |
| `core/access_lifecycle/runtime.py` | 反向完成事务中验证正式效果并向源申请追加去重的补偿结果事件 |
| `data/policies/access-control@2026.3.md` | 新版本制度对齐 HR/模板、自动关口、生效时间、付费阻断与收据限定回滚；保留旧版本和旧引文 |
| `apps/web/src/RequestForm.vue`、`ConversationPanel.vue`、`RequestDetail.vue`、`StageTimeline.vue`、`workflow.ts` | 自然语言/表单选可信人员，显示HR/模板依据、生效时间、真实逐步结果及时间线 |
| `tests/test_p5_onboarding_integration.py`、`test_p5_onboarding_rollback_integration.py`、`test_p5_hr_concurrency_integration.py` | 新实际 API/数据库/OPA/MCP 回归及 HR/模板并发、异常事实变更防御 |
| 现有审批/执行/后台/记忆兼容测试 | 通过原业务服务构造旧冻结申请，继续验证原授权、幂等、收据和恢复；不为新 HTTP 提交放开旧自由文本身份 |
| `tests/test_asset_inventory_integration.py` | 历史迁移夹具在 head 用真实供应方生成状态/收据，再降级和升级；finally 保证恢复，不绕过当前 writer 的安全检查 |
| `tests/p5_browser_acceptance.py`、`scripts/p5_browser_acceptance.mjs` | 实际 Edge 页面、HTTP API/worker 子进程与 MCP 验收 |

新自动流程没有扩展 OPA 能力白名单：复用既有主管/安全阶段审批规则，向它提供服务端
冻结的候选范围并明确排除 requester 与目标人员。P7 之前拒绝 `money.*`。

## 真实部分与替身边界

- PostgreSQL 为本机真实服务。每次数据库命令都由 `scripts.verify_integration` 创建
  随机 `caseflow_verify_*`，执行 `upgrade head → downgrade base → upgrade head`，
  finally 删除自己建立的库；没有 downgrade/清空演示库。
- OPA 为本机真实 1.4.2 二进制/服务，策略使用当前仓库 Rego。
- 核心联动测试的 API 是实际路由 + ASGI transport；worker 是真实 BackgroundJobs，
  供应方为真实 MCP 客户端/stdio 子进程和持久 MockCorp。
  完整套件也包含原有策略/接口替身和纯类型测试，测试总数不等于同等数量的真实协议测试；
  P5 跨边界正式场景使用 `closed` 的真实 OPA，独立进程及页面证据另列。
- 真实页面专项另外启动实际 HTTP API、生产 worker 子进程、独立 Redis 队列和 Edge；
  不使用浏览器 route mock 或工具响应替身。
- 人员、目录、模板、初始资源及竞争数据是隔离合成 MockCorp 数据。故障通过预演后
  用供应方领域服务创建竞争邮箱造成唯一性冲突，不用 SQL 编造成功效果。
- 本轮页面/联动关闭外部模型提供方，使用现有确定性解析与可信模板；没有付费 LLM
  或真实 SaaS 调用证据，不将自然语言入口通过等同于外部模型质量验收。
- 前端组件测试含 API 桩；组件通过数不计为真实页面通过。没有接入真实 HRIS、
  企业 SSO 或第三方付费服务，也不宣称终止了真实企业会话。

## 执行记录

| 命令 | 本轮结果 |
| --- | --- |
| `uv run pytest -m "not integration" -q --tb=short` | 新制度最终冻结快照 538 passed，390 deselected，115.63s |
| `uv run python -m scripts.verify_integration tests/test_p5_onboarding_integration.py tests/test_p5_onboarding_rollback_integration.py tests/test_p5_hr_concurrency_integration.py -v --tb=short` | 制度更新前业务冻结快照 24 passed，203.94s；隔离库已删除并只读确认不存在；更新后纳入完整集成 |
| `uv run python -m scripts.verify_integration tests/test_p5_onboarding_rollback_integration.py -m integration -q --tb=short` | 源申请补偿投影补丁后 2 passed，61.68s；隔离库已删除 |
| 四批 `uv run python -m scripts.verify_integration <文件集合> -m integration -v --tb=short` | 新制度最终快照 390 passed，无遗漏/重复/失败/错误/skip/xfail；具体可复制命令、集合与各批 JUnit 见下文 |
| `opa test policies tests/policies` | 真实 OPA 1.4.2，51/51 passed |
| `opa fmt --diff --fail policies tests/policies` | 通过；修正既有 P4 `tests/policies/access_lifecycle_test.rego` 的格式，仅空白，无生产策略变化；其后重跑 51/51 |
| `uv run ruff check .`、`uv run ruff format --check .` | 新制度最终冻结快照通过；322 files already formatted |
| `git -c core.whitespace=cr-at-eol diff --check` | 通过；保留 Windows CRLF，默认命令对 CRLF 的告警不作为内容尾空格处理 |
| `npm test`（`apps/web`） | 最终 UI 快照 12 文件 / 70 tests passed |
| `npm run build`（`apps/web`） | 最终 UI 快照 vue-tsc 与 Vite 通过，52 modules |
| `uv run python -m scripts.verify_integration tests/p5_browser_acceptance.py -m integration -q --tb=short -s` | 新制度最终快照 3 passed，166.39s；wrapper 明确输出隔离库已删除 |

新增制度的受影响检查：

```powershell
uv run pytest tests/test_rag.py tests/test_planning.py tests/test_planning_api.py tests/test_policies_api.py tests/test_p5_onboarding_policy.py -m "not integration" -q --tb=short
uv run python -m scripts.verify_integration tests/test_rag_integration.py::test_p5_current_policy_and_historical_citations_coexist tests/test_p5_onboarding_integration.py::test_employee_self_onboarding_is_hr_bound_scoped_and_idempotent -m integration -q --tb=short
```

分别 **85 passed / 11.59s**、**3 passed / 24.42s**，第二条隔离库已删除。
这些是完整套件的子集，不累加为独立总数。

新增制度后的离线检查也已实际运行：

```powershell
uv run python -X utf8 -m eval.run_rag_eval --json tmp/p5-verification/rag-eval-current.json
uv run python -m eval.run_guardrails_eval --json tmp/p5-verification/guardrails-eval-current.json
uv run python -m scripts.w5_plan_demo --check
```

RAG 16 例 recall@5=1.000、MRR=0.812、版本冲突解析=1.000；护栏 60 对抗 +
30 正常输入的危险操作拦截率=1.000、误拦率=0.000；W5 五场景通过。W5 明确使用
本地 OPA 替身/MockCorp 适配器，不能算真实授权协议或新 P5 提交路由验收。
RAG 首次命令因 Windows GBK 控制台不能输出勾号而退出 1；随后以 `-X utf8`
重跑完整命令并成功写入结果，不把失败轮记为通过。

前端格式命令在 `apps/web` 执行：

```powershell
npx prettier --check src/RequestForm.vue src/ConversationPanel.vue src/workflow.ts src/RequestDetail.vue src/StageTimeline.vue tests/workspace.test.ts tests/conversation.test.ts tests/stages.test.ts ../../scripts/p5_browser_acceptance.mjs
```

结果通过；另对 `tests/p5_browser_acceptance.py` 执行 Ruff lint/format，均通过。
制度更新前业务冻结批次日志为 `tmp/p5-verification/final-targeted-20261030.log`，对应精确清理证据为
`targeted-database-cleanup.json`。UI/浏览器输出摘录为
`ui-browser-final-20261030.log`，该文件明确是工具输出摘录，不是完整 stdout 重定向。
新增制度后浏览器的最终完整输出为 `browser-current-policy-20261030.log`。
前端组件与构建通过后未再改 UI，随后仅变更制度/后端测试及文档，因此没有重复构建。

过程中未降低安全断言、跳过或 xfail。早期回滚夹具因缺供应方要求的邮箱被拒；补齐后
详细输出证明普通 read 模板确实单关口且已产生工单，所以改用邮箱唯一性竞争来证明
可自动处置的差异回滚，保留无法安全处置的工单为人工边界。
页面准备经历 TEMP 权限问题、脚本选择器过宽，真实页面又发现身份 API 路径和
预演/提交 memory 正规化不一致；均修复后重跑，失败轮没有记作通过。
中间 P5 批次曾为 14 passed / 2 failed；修复的是错误的回滚夹具与路径假设，
没有把状态断言降成“任意成功”。两轮完整集成曾主动中止以补齐源页回滚结果与
非空 memory 缺口，均由 wrapper 完成清理；随后制度一致性复核发现检索制度仍称
“无 HR 确认/显式开工”，第三轮在 13 项通过后有序中止并清库，新增 2026.3 版本。
所有中止轮均不计全量通过，更新后重新执行受影响检索、P5 和完整回归。

最终集成按四个互不重叠的文件集合、四个独立验证库并行运行，共覆盖冻结收集的
390 个 integration node ID。D 批首次运行出现 7 failed、102 passed、116 errors：
首因是历史迁移测试先降到 0013，再用当前供应方写入；当前 writer 的 P4 安全检查
依赖 0018 的 `access_lifecycle_fences`，因此缺表。该构造位于原 try/finally 之外，
库未升回 head，后续错误级联。没有据此跳过生产安全检查或修改已应用迁移。
仅修测试夹具：在 head 通过真实供应方生成业务状态/收据，再将降级、升级与全部
原断言纳入 finally 恢复 head 的范围。状态、收据不变及不编造映射/metadata 的断言
全部保留。独立隔离复验该项 1 passed / 5.76s，wrapper 输出验证库已删除。
首次 D 失败记录保留，整个 D 集合重跑 225 passed；首次失败不计为最终通过。

冻结集合为 `tmp/p5-verification/final-integration-manifest.json`，可复制的完整四批与
D 重跑命令为同目录 `final-integration-commands.txt`。每批独立数据库、pytest cache
和 JUnit，不共享可被迁移测试降级的 schema。四份成功 JUnit 的 node ID 并集已精确
对照完整 390 项，无重复、skip、xfail 或错误；子集和中途进度没有累加到通过总数。

| 最终批次 | 覆盖 | 结果 |
| --- | --- | --- |
| `a_lifecycle_scope` | P4 生命周期/范围交错及人员边界，35 项 | 35 passed / 1931.52s；exit 0，wrapper 清库，JUnit 无失败/错误/skip |
| `b_mcp_workflows` | MCP 工具、P5、P2，88 项 | 88 passed / 2561.02s；exit 0，wrapper 清库，JUnit 无失败/错误/skip |
| `c_versions_parent` | 每动作版本/ABA、父资源实例证据，42 项 | 42 passed / 2379.60s；exit 0，wrapper 清库，JUnit 无失败/错误/skip |
| `d_remaining-rerun` | 其余 P0/P1/盘点/审计/预演/旧 Saga 等，225 项 | 225 passed / 1732.43s；exit 0，wrapper 清库，JUnit 无失败/错误/skip；3 deselected 为非集成测试，由 538 项批次覆盖 |

最终汇总为 `tmp/p5-verification/final-integration-results.json`，清理记录为同目录
`final-integration-database-identities.json`。2026-10-30 03:03:50 Asia/Shanghai 的
只读 `pg_database` 核对确认：首次四批与 D 重跑共五个本轮验证库全部不存在；汇总
过程没有删除其他库。其他专项/浏览器命令也分别输出自己的 finally 清理成功。
原 D 失败日志/XML 保留为 `d_remaining.log/xml`，成功重跑另存
`d_remaining-rerun.log/xml`。P5 专项 24 项包含在 B 内，不重复计数。

## 场景覆盖与兼容

| 场景 | 当前证据 |
| --- | --- |
| 员工真实预演/提交、主管批准、自动 MCP 创建 4资源/4收据、临时授权台账 | 正式 P5 测试通过 |
| write 高危权限停第二关，主管不能代安全批准，安全通过后自动完成 | 正式 P5 测试通过 |
| HR/主管代办范围、自审批与受益人签字拒绝、目标员工可见/同部门其他人不可见 | 正式 P5 测试通过 |
| 自由姓名新提交、伪造事实/资源、付费请求拒绝 | 正式 P5 测试通过 |
| 未来日期不提前写、持久 due_at、HR版本变化阻断 | 正式 P5 测试通过 |
| HR/模板同 expected_version=0 并发登记 | 各恰一名 v1 赢家、一名 409；没有覆盖赢家 |
| 模拟同版本 HR username/起止日/确认人异常变更 | 4 个隔离 SQL 故障用例，批准后 worker blocked，零创建效果；不称普通业务 API 路径 |
| 同 creation key 重放原结果、不同 key 已有账号冲突、重复worker无重复资源 | 正式 P5 测试通过 |
| 当前制度与历史引文 | 生产检索及真实 PostgreSQL 均按 10/28、10/30 分别选中 2026.2、2026.3；P5 实际 API/OPA 原文回看通过，旧 quote 套新版返回 409 |
| 真实竞争失败→收据限定 P4 回滚→仅本次账号 inactive、无关邮箱/人员不变 | 回滚专项2项通过 |
| 真实页面成功/故障、API/worker强杀重启、刷新恢复 | 3 项通过，具体证据如下 |
| P0/P1 审计/三层授权、P2、P3、P4、旧Saga、预演、数据库隔离回归 | 四批完整 integration 390 项通过，逐 node ID 核对，无遗漏/重复/跳过 |

新 HTTP 提交不再允许自由文本身份。旧 v1/v2 已冻结申请继续原流程，不迁移或重写
snapshot/plan_hash/receipt/audit。旧兼容测试通过生产 planner、只读预演授权与
`ApprovalService.create` 构建历史夹具，保留原签字、事务/审计、供应方、幂等与恢复断言；
这些旧夹具的提交是业务服务调用，不再宣称它们证明新 P5 HTTP 提交。新 P5 独立测试
证明新的实际路由，且无 ID 的手工/自动新提交均拒绝。

## 真实页面与可重复演示

依赖本地 PostgreSQL、Redis、真实 OPA、Node/前端依赖与 Edge（Linux 为 Playwright
Chromium）。先在 `apps/web` 执行 `npm ci`、`npm run build`，再从项目根目录执行
上表的 `tests/p5_browser_acceptance.py` 命令。脚本创建合成目录、HR/模板与供应方初始
数据，启动实际 HTTP API、worker 和 MCP 子进程；不需要登录演示库或额外点 execute。
每次均创建并 finally 删除自己的隔离库，截图/逐次请求 JSON/API 与 worker 日志留在
`tmp/p5-browser/<场景>-<随机后缀>/`。

本次最终证据：

| 场景与目录 | 实测对象/结果 |
| --- | --- |
| `success-d86e151d4e` | 真实设置页建立 session 并选择非空 memory，表单提交。第一关后 user/mailbox/ticket 各 1，member 为 0；安全批准后 4 个稳定正式收据、1 条临时授权、21 个事件 |
| 同上重启证据 | API PID 137628→97476，worker 229496→152584；在第二关等待期间强杀并重启，页面刷新仍在同关，批准后自动完成 |
| `failure-1895a96bbe` | 自然语言提交；预演后实际竞争邮箱使本次创建 user 后以 `mailboxes_already_exists` 停止；独立 P4 批准产生 1 条停用收据，仅停本次 user；无关 user/mailbox 保留 |
| 同上源页证据 | `related_rollbacks.status=succeeded`、收据证明事件及页面“回滚已完成”；源状态仍 blocked、原 journal 不变；snapshot/hash 不变另由正式 API 回滚测试断言 |
| `delegated-5126c89305` | HR 用真实表单代办；目标 employee 刷新实际页面可读；其他部门详情 404 |

以上目录的 `verification.json` 为对象/收据/进程结果，
`05-browser-observe-emp/page.png` 为成功和故障源页最终截图，已人工检查显示内容。
后台事件/详情授权由服务端控制，页面没有读取原始全租户状态。
最终成功页面的实际 preview 与持久 snapshot 引用 `access-control@2026.3.md`，
不再引用旧的 `access-control@2026.2`。旧轮证据保留作过程记录，不冒充更新后的通过。

## 未开放与边界

既有账号明确冲突，尚不自动接管；岗位授权自动复用未单独实现，复用的是当前有效
HR 人事/日期确认。到期记录已落库，P6 调度执行留待下一阶段。
回滚必须另行准备、确认和独立批准；缺四系统完整盘点证据时阻塞，不能默认没有账号。
已创建工单没有删除原语，显示保留与人工处置。未知效果先对账，不能盲目逆操作。
P7 前没有新付费自动入职，也没有真实 SaaS/SSO 验收或远端 CI 运行证据。

新增制度文件改变整目录 `corpus_digest`，旧 W11 评测 baseline 保留，不能作为本次
“同输入”对比证据，评测门禁的语料摘要不匹配仍应拒绝。未运行新的五轮发布评测或
重建 baseline；原评测的历史 as_of 场景也不证明 P5 HR/多关口语义。本轮以新增的
版本检索、实际 P5 及页面测试证明该范围，未宣称发布门禁验收通过。

没有运行整条远端或本地 CI。对现有 W6–W10、`verify_background_process` 的只读
检查还发现脚本兼容缺口：它们仍用个人 admin 直调供应方种资源（P0/P1 已禁止），
并向新提交路由发送无可信人员 ID/自动办理确认的旧请求（P5 明确拒绝）。前者为
既有未适配行为，后者需迁移演示夹具至明确的历史兼容场景或可信 P5 提交流程。
本轮没有运行这些脚本，不能称实测 CI 失败或通过；没有为让旧脚本通过而开放个人写入、
恢复自由文本建人、增加 skip 或修改 CI 安装/隔离机制。完整发布 CI 与 W11 基线更新
仍是后续发布前的明确工作，不影响本文对新 P5 本地业务闭环的独立验证范围。

本轮没有跨真实生效时刻等待至次日自动开通；未来日期测试只证明持久停车和零提前效果，
真实重启测试发生在第二关。没有专门新增 P5 的 HR 确认人撤权、模板/上级资源变更、
HR 到期瞬间、不同创建键并发双提交以及各类伪造回滚完成证据用例；这些分别依赖
当前代码复核和已有阶段/供应方/效果证据回归，不宣称已逐项做了 P5 端到端实测。
