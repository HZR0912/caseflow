# ADR-0020：六类业务角色、组织范围与三层授权契约（P1）

- 状态：已接受（2026-10-26，P1）
- 关联：`apps/api/auth.py`、`apps/api/settings.py`、`core/policy/opa_client.py`、`policies/authz.rego`、`core/memory/organization.py`、`core/graph/approval_service.py`、`core/jobs/service.py`

## 问题

在 P0 之前，CaseFlow 的权限控制存在四处结构性缺口：

1. **只有 `admin` 能办完一件事。** `policies/authz.rego` 把 `approval.create`、`approval.decide`、`identity.*`、`money.*` 全部锁死在 `admin` 角色下；普通员工无法发起申请，部门主管无法审批，HR、财务、安全管理员三个关键业务角色尚未落地。
2. **用直接工具写权限拒绝合法申请。** `core/graph/workflow.py` 在规划阶段直接用申请人的身份去问 `identity.create_user` 等底层工具写权限。员工“有权申请开通账号”与“有权直接调用 `identity.create_user`”被混为一谈，一旦放开员工申请就会被迫放开员工直写工具。
3. **缺少部门范围、职责分离与撤权封禁联动。** `approval_service.py`、`core/obs/store.py`、`core/memory/service.py` 的读取只区分“本租户全量”和“本人发起”，主管要么什么都看不见，要么看见跨部门全租户数据；多角色用户、导师关系（`mentor_id`）、无主管/高额财务审批人时的“待指派”状态，以及 `org_members.active = false` 人员封禁后的旧 Token 拦截均未闭环。
4. **后台执行绑定个人访问码而非受限服务授权。** `BackgroundJobs` 直接把调用者的 Bearer Token 封进密文，既无法支持“员工提交、主管审批后由服务端受限身份执行”，也缺乏绑定租户、申请、计划哈希、批准步骤集合、策略版本与有效期的 `ConstrainedExecutionGrant` 契约。

## 选项

1. **把 `employee` 和 `team_lead` 直接加进 `identity.*` / `money.*` 的 `_role_action_prefixes`。**
   改动最小，但违反三层权限原则：普通员工将能直接调用工具写接口绕过审批。
2. **在 Python 代码里硬编码各种 `if subject.role == ...` 判断，绕开 OPA。**
   破坏 ADR-0001“所有授权走 OPA”的单一职责边界，导致策略测试与实际运行逻辑脱节。
3. **落可信三层授权：入口层（服务端可信身份 + 在职状态 + 业务范围）+ 决策层（OPA 扩展 `disposition: deny | auto | require_approval`）+ 执行层（`ConstrainedExecutionGrant` 受限服务主体 + 逐操作重验）。**

## 决定

选 3。具体契约如下：

1. **六类业务角色与 `admin` 兼容边界：**
   - 落地 `intern`、`employee`、`team_lead`、`hr`、`finance`、`security_admin` 六类业务角色；保留 `admin` 仅用于开发初始化与受控全量兼容。
   - `AuthCredential` 与 `PolicySubject` 扩展服务端可信属性：`roles`（支持一人多角色）、`department_id`、`managed_departments`、`capabilities`（如 `procurement.approve_high_amount`、`finance.policy.manage`）、`approval_limit_cents`（整数分）、`active`。客户端请求体或 Header 自报的任何身份属性一律拒绝或忽略。
   - **封禁即时生效**：若凭证 `active=false` 或 `org_members` 中该租户成员 `active=false`，认证与执行守卫直接拒绝（`401/403 subject_inactive`），旧个人 Token 立即失效。

2. **能力命名空间与三层分离：**
   - **申请与读取**：`request.create` / `approval.create`（`employee`、`team_lead`、`hr`、`finance`、`security_admin`、`admin`；`intern` 仅限允许的软件/临时权限范围）、`request.read` / `approval.read`。
   - **规划预检与可规划判断**：规划图（`workflow.py`）使用 `plan_mode=True` 向 OPA 询问“该申请及步骤是否允许进入受控审批计划”（返回 `disposition="require_approval"` 时 `allow=true`），但若非管理员申请 `admin.grant`（`permission="admin"`）或越权动作，OPA 仍返回 `deny`（`self_escalation_forbidden`）。
   - **直接工具写操作**：在非规划模式下，普通员工（`employee` / `intern`）对 `identity.*`、`code.*`、`money.*` 的直接执行查询一律返回 `allow=false, disposition="deny"`。

3. **OPA 扩展输入与结构化输出契约：**
   - 输入除 `user / action / resource` 外，可选携带可信 `context`（`plan_mode`、`intent`、`requester_id`、`target_id`、`requester_department`、`target_department`、`managed_departments`、`is_mentor_only`、`risk`、`amount_cents`、`threshold_cents`、`currency`、`plan_hash`、`policy_version`、`prior_approvers`、`has_qualified_approver`、`service_grant` 等）。
   - 输出在保持 `allow: bool` 与 `reason: str` 兼容的基础上，新增 `disposition: "deny" | "auto" | "require_approval"`、`required_capabilities: list[str]`、`constraints: dict`。
   - 职责分离硬规则：
     - 同一申请禁止自审批（`user.id == context.requester_id` → `self_approval_forbidden`），即使拥有多角色也不可绕过；
     - 多关口禁止同一人切换角色重复签字（`user.id in context.prior_approvers` → `duplicate_approver_forbidden`）；
     - 导师关系（`is_mentor_only=true`）不授予审批权（`mentor_not_approver`）；
     - `hr` 不能批准财务付款（`hr_cannot_approve_finance`）；
     - `security_admin` 不能凭技术角色批准采购（`security_admin_cannot_approve_procurement`）；
     - 采购金额 `>= threshold_cents`（默认 `500000` 分即 5000.00 元整）必须具备 `procurement.approve_high_amount` 且 `approval_limit_cents >= amount_cents`；
     - 缺少合格主管或高额审批人时，显式标记 `pending_assignment`（`approver_unassigned`），绝不自动降级给普通主管或技术管理员。

4. **全链路统一组织可见性范围（Visibility Scope）：**
   - 本人始终可见自己发起的申请、审计链、历史与 Trace；
   - `team_lead` 仅可见本人及所负责部门树（`org_departments` 递归子部门或 `managed_departments`）内的申请、历史、审计链与关联 Trace；跨部门与跨租户申请返回空列表或 `404`；
   - `hr`、`finance`、`security_admin` 按职责范围可见对应业务类型的申请；
   - 列表、详情、历史搜索、审计链、Trace 回放共用同一套服务端范围解析器，不建表外旁路。

5. **受限服务执行契约（`ConstrainedExecutionGrant`）：**
   - 定义由服务端 `PlanCipher` 签发的 `ConstrainedExecutionGrant`，绑定 `tenant`、`request_id`、`plan_hash`、`allowed_operations`、`policy_version`、`approved_by`、`issued_at`、`expires_at`。
   - 执行时使用受限服务主体（`role="system_executor"`，附带已验证的 `service_grant` 上下文），每步工具调用前重验当前 OPA 策略与授权人状态，绝不把申请人临时提权为 `admin`。

## 代价

- OPA 决策返回体增加了 `disposition`、`required_capabilities`、`constraints` 三个字段；`OPADecision` 为向后兼容已有测试桩，对这三个字段提供安全默认值，但对类型仍保持 `strict=True, extra="forbid"`。
- 每次列表/详情/Trace 读取在非全量角色下需要结合组织表计算可见部门集合；当前租户规模下一次轻量查询即可完成。
- 历史已入库申请的 `snapshot` 与 `plan_hash` 保持原样不回改；新增的路由与待指派计算通过独立视图字段（`routing`）与动态校验提供，确保已有 `plan_hash` 与幂等键 100% 兼容。

## 复核点

进入 P2（多关口节点审批与自动接续）和 P3（MCP 网关）时，直接复用本 ADR 定义的 `ConstrainedExecutionGrant` 与 OPA `disposition` / `required_capabilities` 输出，不再引入第二套执行凭证格式。
