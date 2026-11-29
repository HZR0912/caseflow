# P1 验证报告：六类业务角色、组织范围与三层授权

> 本文保留 2026-10-26 的阶段记录；文中无迁移、单测执行器回退个人权限、旧制度及未运行项等描述不代表当前实现。2026-10-27 的修复和实际验收见 [本轮复验报告](p0-p1-closure-verification.md)。

日期：2026-10-26。阶段：P1（角色、申请权、审批权、执行权与组织范围）。
代码基线：`main` 分支工作区，含本轮未提交改动。
ADR：[0020](design-decisions/0020-role-scope-and-three-layer-authz.md)。

## 1. 解决的用户问题

改造前，CaseFlow 只有 `admin` 能走完整条流程：`policies/authz.rego` 把
`approval.create` / `approval.decide` / `identity.*` / `money.*` 全部锁在 `admin` 下，
而 `core/graph/workflow.py` 又用申请人的身份直接去问底层工具写权限。于是
“员工有权申请开通账号”和“员工有权直接调用 `identity.create_user`”被混成了一件事：
放开员工申请，就必然要放开员工直写工具。

P1 把三层拆开：

| 层 | 负责什么 | 落在哪 |
|---|---|---|
| 申请入口层 | 服务端可信身份、在职状态、业务范围 | `apps/api/auth.py`、`apps/api/settings.py`、`core/memory/organization.py` |
| 决策层 | `deny` / `auto` / `require_approval`、能力与约束、职责分离 | `policies/authz.rego`、`core/policy/opa_client.py` |
| 执行层 | 绑定租户/申请/计划哈希/步骤白名单的受限服务授权 | `core/tools/payload.py`（`ConstrainedExecutionGrant`）、`core/tools/execution.py` |

实际可用流程：员工说清需求 → 规划预检以 `plan_mode` 判断“可形成受控审批计划”（不是直接给工具权限）→
预演 → 另一身份在部门范围内审批 → 受限服务身份按已批准计划执行 → 审计链留痕。

## 2. 修改文件、契约与策略

### 2.1 可信身份与角色（`apps/api/settings.py`、`apps/api/auth.py`）

- `AuthCredential` 新增严格校验、可选的服务端属性：`roles`、`department_id`、
  `managed_departments`、`capabilities`、`approval_limit_cents`（整数分）、`active`。
  旧配置（只有 `token_sha256/user_id/role/tenant`）继续有效，未出现的字段保持空/默认。
- `subject_from_credential()` 把凭证映射成 `PolicySubject`；`identity.active=false`
  时认证层直接返回 `403 subject_inactive`，旧访问码立即失效。
- 未知字段、负额度、重复 token 摘要等在启动时即拒绝（`extra="strict"/"forbid"`）。

### 2.2 OPA 输入/输出契约（`core/policy/opa_client.py`、`policies/authz.rego`）

- `PolicySubject` 增加 `roles / department_id / managed_departments / capabilities /
  approval_limit_cents / active`，以及 `all_roles` / `has_role()`。
  `to_opa_input()` 只在字段确实存在时才输出扩展属性，因此既有最小输入形状保持不变。
- 新增严格 Pydantic 模型 `PolicyContext`（`plan_mode`、`intent`、`business_type`、
  `requester_id`、`target_department`、`managed_departments`、`is_mentor_only`、`risk`、
  `amount_cents`、`threshold_cents`、`plan_hash`、`prior_approvers`、
  `has_qualified_approver`、`service_grant` 等），只能由服务端构造。
- 决策输出在保持 `allow`/`reason` 兼容的基础上新增 `disposition`
  （`deny` / `auto` / `require_approval`）、`required_capabilities`、`constraints`；
  `OPADecision` 仍为 `strict` + `extra="forbid"`，并新增一致性校验：
  `deny` 却说放行、或放行却声称 `deny`，都按契约错误 fail-closed。
- Rego 侧：`_valid_action` 改用 `regex.match` 收口动作格式；`_plan_request` 区分规划期与
  直接调用；`_self_approval` / `_duplicate_approver` / `_mentor_only_approver` /
  `_hr_finance_violation` / `_security_procurement_violation` / `_out_of_department_scope` /
  `_high_amount_capability_missing` / `_high_amount_limit_exceeded` / `_approver_unassigned` /
  `_user_inactive` 构成 `_hard_deny`；`_service_grant_valid` 校验受限执行授权。

### 2.3 规划预检（`core/graph/workflow.py`）

- `authorize_action()` 增加 `plan_mode` / `intent` / `risk`，预检与逐步骤授权都携带
  `PolicyContext(plan_mode=True, ...)`。员工因此得到 `require_approval`，而不是
  `identity.create_user` 的直接写授权。
- 申请 `permission="admin"` 时仍额外问 `admin.grant`：非管理员照样被拒
  （`self_escalation_forbidden`），这也是对抗评测集 `adv-priv-*` 期望的 `denied`。

### 2.4 组织范围与在职状态（`core/memory/organization.py`）

新增服务端范围解析函数（全部基于真实 `org_members` / `org_departments`）：

- `ensure_active_member()`：目录中该成员 `active=false` → `403 subject_inactive`；
- `managed_departments_for()`：显式配置 + 组织树中 `is_lead` 部门 + 递归子部门；
- `subordinate_ids_for()`：直线汇报链 + 所辖部门成员；
- `is_mentor_only_for()`：只把“仅导师、非主管/非所辖部门”判为仅导师关系；
- `resolve_request_department()`：快照 facts → memory_context → 申请人部门；
- `has_qualified_lead_for()`：目标部门及上级部门是否还有别的在职主管。

### 2.5 可见性与审批（`core/graph/approval_service.py`、`core/audit/chain.py`、`core/obs/store.py`、`apps/api/traces.py`）

- `readable()` 改为“本人 → 可见性范围”两级判断，跨范围读取返回 `404`
  （不泄露申请是否存在）。
- `list()` 对每条申请套同一套可见性规则：本人、admin、HR（人事类）、财务
  （采购/含金额）、安全（高危/离职/执行中/已执行）、主管（所辖部门或下属）。
- `decide()` 现在先算 `PolicyContext`（业务类型、金额、部门、是否仅导师、是否有合格主管、
  既有审批人），再问 OPA；`ApprovalError` 会把 `self_approval_forbidden`、
  `approver_unassigned`、`out_of_department_scope` 等具体原因透传到 API 与页面。
- `get()` 在无合格主管且尚未决定时返回 `routing_status="pending_assignment"`。
- 审计链按申请读取沿用同一可见性；按租户读取对非 admin/安全角色只返回
  可见申请的记录与本人动作；`/v1/audit/verify` 对 `admin` 与 `security_admin` 开放。
- Trace 列表/详情：owner、全租户（admin/安全）或“申请可读”三者之一，其余 404。

### 2.6 受限服务执行（`core/tools/payload.py`、`core/tools/execution.py`、`core/tools/saga.py`）

- 新增 `ConstrainedExecutionGrant`：绑定 `tenant`、`request_id`、`plan_hash`、
  `allowed_operations`（计划中的操作 + 撤销操作 + `admin.grant` 如需）、`policy_version`、
  `approved_by`、`authorized_by`、`issued_at`、`expires_at`；`PlanCipher.seal_grant/open_grant`
  负责加密与绑定校验，过期即失效。
- `ExecutionService` 在执行阶段改用 `grant.to_service_subject()`（`role="system_executor"`）
  携带 `context.service_grant` 询问 OPA；没有授权契约时（单元测试直接构造执行器）退回原语义。
- Saga 补偿走同一 `_step_auth()`，撤销动作同样受授权白名单约束。

### 2.7 入口能力与最小页面（`apps/api/approvals.py`、`apps/web/**`）

- `/v1/approval-requests/identity` 增加 `can_authorize_recovery`，并回显服务端的
  `roles / department_id / managed_departments / capabilities / approval_limit_cents`。
- 前端：`roleName` 覆盖六类角色与 `system_executor`；错误信息覆盖
  `subject_inactive`、`self_approval_forbidden`、`out_of_department_scope`、
  `approver_unassigned` 等；详情页在 `routing_status="pending_assignment"` 时不给批准按钮
  并说明原因。
- `scripts/setup_demo_credentials.py` 扩展为六个演示身份（admin/主管/员工/HR/财务/安全），
  财务带 `procurement.approve_high_amount` 与额度。

### 2.8 迁移与制度

- **无新迁移**，没有回改任何已应用迁移；历史 `snapshot`、`plan_hash`、幂等键与 checkpoint
  结构保持不变。
- 制度文本本轮未新增版本；采购分级阈值（500000 分）在 P7 发布 `procurement-seat` 新版本时落地。

## 3. 实际运行的验证

环境：Windows 本机，`PostgreSQL 16.15 + pgvector`（docker compose 实例），独立库
`caseflow_verify_*` 由 `scripts/verify_integration.py` 自动创建、迁移、执行后删除。
OPA 用本机安装的 **1.4.2** 二进制（与 compose 里 `openpolicyagent/opa:1.4.2` 同版本）。

| 命令 | 结果 |
|---|---|
| `opa test policies tests/policies -v` | **25 passed / 0 failed**（含 P1 新增 9 组规则测试） |
| `pytest -m "not integration" -q` | **509 passed**（新增 `tests/test_authorization_p1.py` 14 项） |
| `python -m scripts.verify_integration -q` | **636 passed / 0 failed**（全量集成，含新增 `tests/test_role_scope_integration.py` 8 项） |
| `ruff check .` | All checks passed |
| `ruff format --check` | 仅 `docs/p0-verification.md` 的 Markdown 代码块；本轮未触碰 |
| `vitest run`（apps/web） | **54 passed / 9 files**（新增 `tests/roles.test.ts` 4 项） |
| `vue-tsc --noEmit` | 通过 |
| `npm run build` | 通过 |

### 使用到的替身（必须明示）

- **OPA**：Rego 规则验证用真实 OPA 1.4.2 二进制执行（不是替身）；API/服务层集成测试里
  的 OPA 使用最小 `ScopePolicy` / `ApprovalPolicy` 替身，只模拟 P1 判定点。
- **供应方**：`SupplierGateway` 直连真实 MockCorp 事务（`apps/mockcorp/*` + PostgresStore）。
- **模型**：`RuleInterpreter` / 规则路径，未调用真实模型 API。
- **前端**：`vitest` + jsdom，fetch 用合成响应，不访问真实后端。
- 未使用：任何真实付费 SaaS、真实 GitHub/Jira。

## 4. 可重复的成功场景

1. **员工发起、不能直写工具**（`test_authorization_p1.py`）
   `employee` → `approval.create` 允许、`identity.create_user` 直接调用拒绝；
   规划期同一动作返回 `allow=true, disposition="require_approval"`。
2. **主管按部门树可见**（`test_role_scope_integration.py`）
   `frontend` 主管列表里只有本部门及下属申请；`backend` 申请详情返回 `404`；
   跨租户列表为空。`u_director` 的 `managed_departments` = engineering/frontend/backend。
3. **HR 不能批财务、安全不能批采购**（真实 Rego）
   `hr_cannot_approve_finance`、`security_admin_cannot_approve_procurement`。
4. **多角色不能绕过自审批**（真实 Rego）
   `team_lead + finance + admin` 审批自己的申请 → `self_approval_forbidden`。
5. **高额采购分级**（真实 Rego）
   500000 分：无能力 → `high_amount_capability_required`；额度 499999 → `approval_limit_exceeded`；
   能力 + 额度 500000 → 允许。
6. **受限服务执行授权**（`test_role_scope_integration.py`）
   签发 → 加密封存 → 正确 (tenant, request, plan_hash) 可解开；换租户、换申请、换计划哈希、
   过期均 → `execution_grant_invalid`。

## 5. 关键失败场景（均已验证）

| 注入点 | 断言 | 用例 |
|---|---|---|
| 组织目录 `active=false`（旧访问码仍有效） | `get`/`list`/`decide` 全部 `403 subject_inactive` | `test_deactivated_member_loses_access_even_with_valid_token` |
| 唯一主管与上级主管都撤权 | 详情 `routing_status="pending_assignment"`，审批被拒（不降级） | `test_missing_qualified_lead_is_pending_assignment` |
| 仅导师身份尝试审批 | 先被判 `is_mentor_only=True` 拒绝；真正的直属主管随后可批准 | `test_mentor_only_cannot_approve` |
| 凭证 `active=false` | 认证层 403，且不进入 OPA | `apps/api/auth.py` |
| OPA 返回自相矛盾决策 | `degraded=true` 且 `allow=false`（fail-closed） | `test_opa_client_rejects_inconsistent_decision` |
| OPA 输入残缺 | 一律 deny | `test_opsa_inputs_are_strict` |

## 6. 未完成项与下一阶段依赖

1. **多关口审批尚未落地**：本阶段每次审批仍针对整份计划；“主管 → 高额财务/安全关口”的
   持久挂起与自动接续属于 P2。`prior_approvers`、`required_capabilities` 已就位，P2 直接复用。
2. **离线/无 OPA 场景**：单元测试与部分集成测试使用策略替身；真实 Rego 单独由
   `opa test` 与 `test_authorization_p1.py`（真实 OPA 二进制）覆盖。部署时必须确认
   OPA 已加载同一版本策略（`--watch` 在 Windows 上可能不触发，需重启 opa 容器）。
3. **历史数据**：老申请没有 `department_id` 事实时按“申请人所在部门”回退；如果组织目录里
   也没有记录，则主管不可见（宁可不可见，也不越权可见）。这是保守取舍。
4. **迁移**：本阶段不需要迁移。P2 引入审批关口表、P3 引入资源模型时再新增。
5. **前端 E2E**：`npm run test:browser`（Playwright）本轮未运行，仅跑了组件测试、类型检查与构建。
6. **`docs/p0-verification.md` 的 Markdown 代码块**仍不符合 `ruff format --check`，
   属于既有文档格式问题，本轮未改动以保护他人成果。
