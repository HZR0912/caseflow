# P0/P1 剩余问题修复与复验

> 后续预演授权与信息读取边界修复、当前复验结果见 [预演专项报告](preview-authorization-verification.md)。本文数字保留为上轮历史结果。

日期：2026-10-27。范围：现有整单审批、HTTP 执行、组织可见性与恢复；未开展 P2–P9 新业务。
工作区包含本轮开始前的已修改及未跟踪成果，均保留；未 reset、清理或提交。
契约决策见 [ADR-0021](design-decisions/0021-p0-p1-authorization-closure.md)。

## 1. 真实缺口、状态转换与验收

| 缺口 | 实现位置 | 状态与验收要求 |
|---|---|---|
| 同关口重试被重复签字规则拒绝；决定提交后无法合法恢复 | `approval_service.py`、`authz.rego` | `awaiting_approval → 已提交决定 → approved_ready/rejected`；相同重放复用决定及 checkpoint，不增加签字、审计或工具调用；撤权后拒绝 |
| 个人 Bearer 可直接实施供应方写入，后台未真正使用持久受限授权 | `auth.py`、MockCorp HTTP、`execution.py`、`gateway.py`、`provider_auth.py`、jobs、Saga | `approved_ready → queued/running → succeeded`；每次写入独立校验服务身份、父 grant、冻结计划、步骤、解析参数及原幂等键 |
| 入职标签掩盖实际财务动作；目录标记被当作审批能力 | `approval_service.py`、`organization.py`、Rego | 整单满足全部职责；金额按冻结的实际订单数量×单价合计；无合格审批人显式 `pending_assignment`，不能降级技术管理员 |
| 员工看到同部门他人历史、空范围放大、分页先截断、旧 Trace 丢失 | approvals、memory、audit、trace | 共用租户/本人/职责/组织范围规则，过滤后分页，Trace 详情直接按可见申请集合授权 |
| 制度与 500000 分边界冲突 | 新增制度 2026.2 版本 | 当前与历史日期分别检索对应版本，原有条款 ID、原文、偏移和历史引用不变 |

实际可用流程：员工规划与预演 → 提交冻结计划 → 另一名满足整单职责的批准人审批 → 合法执行授权人显式开工 → 专用服务身份逐步执行 → 持久化执行日志、审计与 Trace。未知提交结果沿原键重放核对；不能换键重做或盲目补偿。

## 2. 修改文件与契约

- 审批与范围：`core/graph/approval_service.py`、`core/memory/organization.py`、`core/memory/service.py`、`core/audit/chain.py`、`core/obs/store.py`、`apps/api/approvals.py`、`apps/api/traces.py`。范围由服务本身检查，直接调用审批服务也不能依赖 API 观察器替代授权。
- 执行闭环：`core/tools/payload.py`、`grant.py`、`provider_auth.py`、`gateway.py`、`execution.py`、`saga.py`、`core/jobs/service.py`、`worker.py`、`apps/mockcorp/main.py`、`reconciliation.py`。
- 身份与部署：`apps/api/auth.py`、`settings.py`、`apps/mockcorp/models.py`、`.env.example`、`docker-compose.yml`、`scripts/setup_demo_credentials.py`。服务身份必须在服务端登记为 active system_executor；初始化凭证程序只允许 dev/test，生产拒绝 admin 配置。
- 前端沿用现有待指派/执行流程，`apps/web/src/App.vue` 补充部门/资源拒绝、授权变化/到期/撤销及历史任务阻塞的人类可读错误，避免把已经停止的授权任务提示成普通可重试故障。
- 结构化资源 ID 保真：`core/graph/workflow.py`、`core/memory/models.py`，避免 UUID/资源 ID 偶然命中手机号脱敏规则而破坏资源引用。旧快照不重写。
- 策略及证明：`policies/authz.rego`、`authz_test.rego`、`tests/test_p0_p1_http_closure.py`、`test_mockcorp_integration.py`、授权/审批/执行/后台/审计/检索回归测试。没有把业务主体统一替换成 admin，也没有降低自审批、跨租户或审计原子性断言。

新增迁移 **0012_execution_authorizations**，在 `execution_authorizations` 保存 tenant、request_id、plan_hash、签封 grant、approved_by、authorized_by、issued_at、expires_at、revoked_at。未修改已应用迁移。父 grant 同时绑定允许的步骤/操作、声明参数摘要、批准人与授权人主体快照、策略版本；逐调用 HMAC 凭证再绑定解析后的真实参数、目标和原幂等键。供应方从 PostgreSQL 独立加载父授权、批准记录、加密原计划和 journal 复核，不仅相信网关签名。

保留现有 API 路径；行为收紧如下：

| 入口 | 当前契约 |
|---|---|
| `POST /v1/approval-requests/{id}/decision` | 相同 actor/operation_id/plan_hash/decision/reason 返回原决定；不同内容或 operation_id 为 409，计划不符为 409，原赢家不变；当前身份失效时仍拒绝 |
| `POST .../{id}/recover` | 原批准人按当前 `approval.decide` 资格恢复；他人另需 `recovery.authorize` 和申请范围，且原批准人仍合法；不新增决定 |
| `GET .../{id}` | 无可信合格审批人时返回 `routing_status=pending_assignment`；越范围申请隐藏为 404 |
| `POST .../{id}/execute` | 当前执行权、有效批准计划、有效持久 grant 和幂等保护缺一不可；不能换授权人接管原 grant |
| MockCorp identity/code/money 写入、补偿 | 个人凭据 403；必须为专用服务身份并持有本调用授权；`dry_run` 参数不能绕过写边界 |
| MockCorp `/v1/preview` | 合法个人可只读预演，无业务写入副作用；只返回步骤状态和冲突码，不返回 result/diff 中的余额或已有资源内容 |
| MockCorp state/oplog/原始资源/对账证据 | 全租户供应方检查要求 security_admin + `provider.inspect_tenant`，dev/test admin 保留检查兼容 |

同关口当前决定与 `prior_approvers` 分开；后者仍表示之前关口，不能通过 replay 标记绕开跨关口职责分离。恢复他人决定的 `recovery.authorize` 当前由 security_admin 或 dev/test admin 持有；申请可见范围和原签字人资格仍必须通过，申请人不能借恢复批准自己。

授权或目录状态在每个 forward/undo 调用前重新检查，供应方也独立检查批准人、授权人、申请人的停用状态及当前策略。停用、权限变化、撤销或到期导致任务阻塞，保留已发生效果供对账；重启/重试复用原 grant、原到期时间和原幂等键，不获得更长或更广授权。

## 3. 实际运行的验证

环境：Windows、PowerShell、Python/uv、Docker PostgreSQL 16 + pgvector；OPA 为本机 **1.4.2** 二进制。`scripts.verify_integration` 每次新建随机 `caseflow_verify_*` 库，仅在该新库执行 head → base → head 迁移及测试，结束删除。没有对演示库运行 downgrade 或清理。

| 命令 | 本轮实际结果 |
|---|---|
| `uv run python -m scripts.verify_integration -q --tb=short` | **687 passed / 0 failed / 0 skipped，417.17s**；含最后的 HTTP 预演响应收紧，测试库已删除 |
| `& "$env:LOCALAPPDATA\Programs\opa\opa.exe" test policies tests/policies` | 31/31 通过 |
| `npm test -- --reporter=dot`（apps/web） | 54 项 / 9 文件通过 |
| `npm run build`（apps/web） | `vue-tsc --noEmit` 与 Vite build 通过 |
| `uv run ruff check .` | All checks passed |
| `uv run ruff format --check .` | 219 files already formatted |
| `docker compose config --quiet` | 通过 |
| `git -c core.whitespace=cr-at-eol diff --check` | 通过 |
| `$env:PYTHONIOENCODING='utf-8'; uv run python -m eval.run_rag_eval` | 16 项，recall@5=1.000、MRR=0.833、版本冲突解析=1.000、真实引用通过/伪造引用拒绝；评测日期保持 2026-04-01 |

必要复现与修复记录：前次全套曾有 4 个失败；真实目标部门/资源/待指派用例单跑重现失败，定位为候选扫描把 dev/test admin 当作合格业务审批人，已删除该降级分支。配置不再禁止同一服务端主体持有多个不同 token 的现有兼容场景，但 token digest 仍必须唯一且各凭证独立授权。对应 reconciliation 路由、待指派和真实 worker 进程重启用例均单跑通过，随后第一轮全套 685 项通过。新制度验证的首次运行出现测试调用不存在存储方法的问题，已修正为真实存储读取与现有引文校验；最终结果以上表为准。一次裸 `opa` 命令因 PATH 无该程序失败，随后使用上述绝对安装路径真实执行成功；一次评测因 GBK 控制台无法输出勾号失败，设置 UTF-8 后完整成功。

`p0-verification.md` 代码块补充文本语言标记并检查格式；P0/P1 旧报告添加历史标记，不能把其历史数字算作本轮证明。最后的读取复核发现预演 diff 泄露全租户余额/资源 before/after，已在 HTTP 边界去除 result/diff；定向联动测试 1 passed，最后全套包含此修改。

## 4. 可重复的成功与关键失败场景

以下测试均包含在全套命令中，也可将测试文件或 `文件::函数名` 追加到同一隔离验证命令后定向重跑。

| 场景 | 直接证据 |
|---|---|
| 员工规划/提交/预演成功且无余额/资源 diff 泄露；个人直写 identity/code/money 及补偿均 403，拒绝后供应方业务状态不增 | `test_actual_employee_submit_provider_denials_and_execution` |
| 同关口决定重放成功且 1 条审计；原始 reason 脱敏不混淆；提交决定后故障恢复不二签；撤权后重试拒绝 | `test_decision_crash_replay_conflict_and_revocation`、`test_decision_replay_binds_original_reason_before_redaction` |
| 499999 / 500000 / 500001 分；200000×3=600000 分；能力/额度不足拒绝；security-only、HR-only 不代批，合格 finance+lead 完成 | `test_financial_plan_boundaries_and_roles`；独立采购上下文另由真实 Rego 边界测试覆盖，不声称已开放独立采购业务 |
| 员工同部门也只看本人历史；主管跨部门/跨租户拒绝；专员只见职责业务；101 条其他部门更新不挤掉本部门申请或旧 Trace | `test_scope_before_101_other_department_updates_and_old_trace`、授权/范围集成测试 |
| 目标部门未知、跨范围、资源不属于目标部门拒绝；无组织/主管/能力、仅 is_lead 标记返回待指派；导师/多角色自批拒绝 | `test_invalid_target_department_resource_and_missing_qualified_candidate`、`test_missing_organization_and_no_supervisor_are_explicit`、`test_multirole_self_mentor_and_cross_tenant_cannot_sign_or_read` |
| 目录停用后已有受保护读取/规划/策略/预演入口拒绝旧 token；执行第一步后撤销批准人，第二步不写 | `test_directory_disable_blocks_every_existing_protected_surface`、`test_runtime_approver_disable_stops_next_write` |
| grant 到期、换 tenant/request/plan/step/target/参数/key/策略版本均拒绝；供应方再查当前策略与撤权，业务状态不增 | `test_expired_persisted_grant_and_opa_outage_do_not_write`、`test_response_loss_restart_duplicate_delivery_and_grant_binding`、`test_provider_checks_parent_scope_current_policy_and_revocation` |
| 原键重复投递/响应丢失不产生重复效果；杀供应方及杀 worker 后复用原授权、原 receipt 完成 | `test_http_timeout_then_process_restart_replays_original_result`、`test_actual_worker_process_kill_and_restart_keeps_original_grant` |
| 合法失败沿原成功收据、Saga 范围及独立 undo 操作受限补偿，oplog actor 为 service；未知结果不盲目撤销 | `test_real_http_compensation_uses_source_receipt_and_service_identity` 及原 Saga 未知结果回归 |
| OPA 不可达、未定义、类型错误、矛盾响应、HTTP 错误均拒绝，不产生决定及工具效果 | `test_actual_opa_faults_close_actual_decision_route`、供应方当前策略/故障测试 |
| P0 提交/决定/开工审计故障保持事务原子性；并发单链、跨租户与历史 v1 校验 | `test_audit_chain.py`、`test_background_integration.py` 原有强断言 |
| 新制度生效后命中 2026.2，历史日期命中 2026.1，历史原文和偏移仍可验证 | `test_p1_current_policy_and_historical_citations_coexist` |

联动主证据 `test_p0_p1_http_closure.py` 使用真实 PostgreSQL、真实 OPA HTTP 服务和实际 FastAPI 路由；API 与供应方 HTTP 传输是 ASGITransport，MockCorp 使用 PostgresStore，未用 ScopePolicy/ApprovalPolicy 作为该闭环证明。另有少量 unit/legacy 集成测试继续用策略或网关替身，不能单独证明此边界。响应丢失、故障、目录变更为显式注入；正常业务经规划、申请、决定、执行 API，未通过直接 SQL 制造业务成功。

MockCorp 是虚构供应方替身，但 HTTP 路由、PostgreSQL 事务、幂等、收据、oplog 是真实实现。进程恢复测试另起真实 uvicorn 供应方及生产 worker startup/handler 子进程，并实际终止重建；不等同真实 SaaS 验收。前端为 Vitest/jsdom + mock fetch；本轮未做浏览器 E2E。检索 embedding 为确定性 HashingEmbedder；未调用付费模型、付费供应商或真实 GitHub/Jira。

## 5. 兼容边界、部署与未完成项

- 历史 snapshot、plan_hash、checkpoint、制度 2026.1 原文与幂等键不重写；旧 v1 审计仍可校验。新决定增加原始 payload 摘要；旧决定缺摘要时，只接受能与存储 reason 字面核验的重试，否则使用当前合法恢复路径，不能猜测脱敏前内容。
- 无原始执行参数的旧申请仍需重新预演审批；缺持久父 grant 的旧后台任务返回 `legacy_background_reauthorization_required`，不会自动升级成新服务授权。grant 到期/撤销不能靠显式 execute 或重启刷新。
- admin 仅 dev/test 初始化兼容；不能自审批，也不能直调供应方写入。intern 当前只读本人既有申请/Trace/制度，未开放其低风险申请业务。
- **未完成：撤权后的独立接管/回收授权入口。** 自动 forward 和 undo 一并停止，保留实际状态进入现有只读对账/人工结案；本轮未实现使用新批准人独立接管补偿，不能宣称已自动处理完撤权任务。
- **未验证：浏览器 E2E、部署容器端到端、真实 SaaS、生产容量和跨系统原子撤销。** 当前写入前检查与远端实际提交之间仍有不可控竞争窗口；本轮证明是本地 HTTP/ASGI + 真实数据库和策略链。
- 部署需先在维护流程升级到 0012，并配置持久 execution key、专用 system_executor token、API 与 MockCorp 一致的 call secret 和当前 OPA 策略；本轮仅在新建测试库迁移，未对演示库实施升级或写入新凭证。
- `access-control@2026.2` 与 `procurement-seat@2026.2` 已新增并经隔离检索验证；运行中的演示数据库尚未重新入库。旧引用不会被原地替换。完整 HR 人员关口、可信商品报价、可配置阈值、多关口、独立采购及 MCP 属于后续阶段，未在本轮展开。
