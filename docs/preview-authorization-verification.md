# 预演授权与信息读取边界复验

日期：2026-10-27。范围：当前未提交工作区，仅补预演授权、读取投影和反馈；保留既有 P0/P1 审批、执行与审计修复。未开展 P2–P9。开始前检查 git status；没有 reset、覆盖清理其他成果或提交。

契约见 [ADR-0022](design-decisions/0022-readonly-preview-authorization.md)。本报告替代二次复核中预演缺口的旧结论；旧报告的测试数字仍是历史记录。

## 用户问题与可用流程

新增真实联动拒绝测试在修复前实际失败：员工不能 GET `/v1/state`，但直传单步采购 Plan 到供应方得到 HTTP 200、`ok=true`。复现命令是 `uv run python -m scripts.verify_integration -q --tb=short tests/test_preview_authorization_integration.py`；首次 1 failed，隔离库已删除。这是缺陷证明，不是验收通过。

修复后：员工提交 PlanningRequest → 可信规划器形成 Plan → 当前组织、目标与 OPA 校验 → 服务端签发只读授权 → 供应方独立复核 → 范围内资源预演 → 明确延期核验 → 原整单审批 → 原受限服务执行。预演无需先批准执行。员工可进入 awaiting_approval，但资金显示“待财务核验”，账号唯一性/全局席位容量显示“待资源核验”。有 finance/admin 职责且显式具备 `finance.preview_balance` 者可获得资金可行性反馈；高额审批能力本身不等于总账读取权。

## 修改与契约

| 文件 | 改动 |
|---|---|
| `core/tools/preview_auth.py` | 新增短期只读授权、目的隔离 HMAC、主体/tenant/全计划/逐步操作参数摘要绑定、组织与当前 OPA 校验；签发无公开任意 Plan 接口 |
| `apps/api/approvals.py`、`apps/api/main.py`、`core/graph/workflow.py` | 只对服务端规划结果签发，沿原规划 HTTP 链传递；严格校验响应完整性，延期状态可进入审批，冲突/跳过不能假装通过 |
| `apps/mockcorp/main.py`、`authorized_preview.py`、`preview.py` | HTTP 必须个人凭据加签名，先范围后实际资源读取；SQL 仅投影获准 repo/project/ticket；无财务权不 SELECT 余额或执行资金模拟；原纯模拟器仅内部/离线使用 |
| `core/graph/approval_service.py` | 请求事实验证先检查资源目录归属，再读取单个授权资源；工单查询按获准项目过滤，去除该路径的全租户状态读取 |
| `policies/authz.rego`、`authz_test.rego` | 独立 `preview.authorize` 与 `preview.finance`；主体/范围匹配、活动身份、角色与显式财务能力 |
| `apps/web/src/PlanPreview.vue`、`PlanDag.vue`、`RequestDetail.vue`、`apps/web/tests/dag.test.ts` | 明确显示延期财务/资源检查，避免显示“通过”；新增状态展示回归 |
| `tests/test_preview_authorization_integration.py`、`test_p0_p1_http_closure.py`、`test_authorization_closure.py`、`test_planning.py` | 新真实联动与原回归适配；原个人任意 Plan 通过断言改成必须拒绝，未降低写入、审计、自审批等断言 |
| `scripts/w5_plan_demo.py`、`.env.example`、README、W5 文档 | 离线明确纯模拟；live 限隔离库并接真实只读授权；文档解释密钥和财务能力边界 |
| 新制度 `preview-read@2026.1.md`、ADR 与索引 | 单独新增版本，不改既有制度原文及历史引用 |

没有新增数据库迁移，也未修改 0012 或任何已应用迁移。未改历史 snapshot、plan_hash、checkpoint、执行 grant、正式幂等键或已存决定。只读授权最长 120 秒，每次重查当前身份、组织与 OPA；原期限内允许相同重放，重启不自动续期。不引入另一套审批/执行系统。

`POST /v1/preview` 新增必需头 `X-Caseflow-Preview-Authorization`，与当前个人 Bearer 配合使用；客户端不能选择授权范围。响应仍有 `dry_run/ok/steps`，新增 `ready_for_approval`；步骤可为 `pending_financial_review` 或 `pending_resource_review`。`ok` 仍严格表示所有步骤通过，延期不伪装为成功。结果不返回私有模拟 result/diff；这是读取授权之后的响应最小化。

## 可重复场景

运行 `uv run python -m scripts.verify_integration -q --tb=short tests/test_preview_authorization_integration.py`：

- 员工合法提交（含采购）仍为 awaiting_approval；正常小额申请经另一个主管批准后，原服务执行完成。
- 员工金额 1 分与超过测试租户余额的金额都显示待财务核验；记录真实供应方 SQL，断言没有余额/全租户人员集合读取。不是模拟真实资金校验后隐藏错误码。
- 同一实际 API 签发授权重复预演得到相同响应，业务快照与正式收据数不变，仅增加 dry-run 尝试日志。
- 无签名直传采购或跨部门/不存在项目一律拒绝；变更目标、单价、数量、商品、计划说明、步骤、主体或 tenant 均拒绝，业务读取数为零。
- 使用测试侧服务端签名构造越界目标/财务范围，供应方仍独立复核拒绝。测试签名不是业务签发接口。
- 身份目录停用、凭据角色收回、人员换部门、撤销目标资源归属，已有授权重放拒绝；撤销财务能力后不能重用已签财务授权。
- 正确财务权限可通过实际 PlanningRequest API 得到 insufficient_funds；授权过期、新建供应方实例、重复投递均不续期。只读凭证不能用作写入或补偿凭证。
- OPA 不可用、未定义、畸形响应及当前拒绝均在业务读取前失败。正常链路使用真实 OPA；畸形/未定义响应故障通过明确的 HTTP 响应替身注入。
- live 演示通过真实目录、OPA、PostgresStore 与受授权 HTTP 路由，限 caseflow_verify_*，独立租户结束清理。

## 本次实际验证

| 命令 | 结果 | 边界 |
|---|---|---|
| 首轮原授权联动及复现测试 | 23 passed，184.41 秒 | 真实 PostgreSQL、OPA HTTP、实际 FastAPI 双端路由；修复中间版本 |
| 新预演联动首轮 | 15 passed，1 failed，54.25 秒 | 失败是测试试图提交非法停用 Owner；改为正常组织接口撤销资源归属，未绕过校验 |
| 后端全套 `uv run python -m scripts.verify_integration -q --tb=short` | **703 passed，524.79 秒，无跳过** | 包含原 P0/P1 和新增 16 项预演；收集后再增的供应方独立复核/live 演示 2 项纳入下列最终专项复验；新建 caseflow_verify_* 已清理 |
| 最终预演联动 `uv run python -m scripts.verify_integration -q --tb=short tests/test_preview_authorization_integration.py` | **18 passed，64.56 秒，无跳过** | 16 项加供应方独立复核与 live 演示；曾有测试配置替换导致 live 演示认证失败，改为真实环境配置后单项 1 passed（7.94 秒），本次整文件再次通过 |
| OPA `& "$env:LOCALAPPDATA\Programs\opa\opa.exe" test policies tests/policies` | 34/34 通过 | 本机真实 OPA 1.4.2 |
| `npm test -- --reporter=dot` | 55 项、9 文件通过 | Vue 组件测试，非浏览器 E2E |
| `npm run build` | vue-tsc 与 Vite 构建通过 | 本地前端 |
| `uv run ruff check .`、`uv run ruff format --check .` | 通过 | 226 Python 文件；包括 P0 报告代码块格式 |
| `uv run python -m scripts.w5_plan_demo --check` | 五场景通过 | 明确离线 OPA/状态模拟替身，不作为授权证明 |
| `docker compose config --quiet`、`git -c core.whitespace=cr-at-eol diff --check` | 通过 | 配置/空白检查，不证明部署 |

## 替身、兼容与未验证边界

真实部分：独立 PostgreSQL（非演示库）、迁移、OPA 可执行程序和 HTTP 决策、真实 FastAPI 路由、组织业务服务、MockCorp PostgresStore、原审批与受限执行器。API 到供应方使用 ASGITransport，没有 TCP 供应方进程的预演重启验收；重启场景是新建供应方应用实例复用原授权。保留的原执行强杀/重启测试另有真实进程覆盖。

替身部分：MockCorp 本身是本地合成供应方，不是真实付费供应商；合成身份与资源；明确故障注入的 OPA 无效响应；前端组件 fetch 替身。SQL 记录器只观察真实连接，不替换数据或执行结果。离线 demo 明确为纯模拟，不能证明 HTTP 安全。

没有运行浏览器 E2E，没有发布服务、改演示数据、调用真实付费工具或验证已运行容器升级。需要部署双方匹配的既有 provider_grant_secret 并加载新 Rego；缺失或不匹配时拒绝。当前财务能力是租户总账可行性反馈权限，不能给只应读取部门预算的人配置。

当前外部账号归属/资源容量模型尚不足，账号唯一性与全局席位容量明确延期到原正式受限执行核验；没有声称这些检查已完成。预演不锁定资源或资金，正式执行仍可能冲突。无目录 admin 不能再经 HTTP 任意预演。此轮不增加财务自动审批、预算预留、人员映射、MCP、P2 多关口或 P3 新业务。
