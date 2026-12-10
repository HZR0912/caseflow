package caseflow.authz

import rego.v1

# ---------------------------------------------------------------------------
# 策略层的第一原则：fail-closed。
# 缺少角色或动作、角色未登记、动作命名空间没有匹配、用户已封禁时默认拒绝。
# P1 扩展：
# - 落地 intern / employee / team_lead / hr / finance / security_admin 六类业务角色，
#   保留 admin 用于开发与初始化兼容，新增 system_executor 用于受限服务执行；
# - 区分 request.create / request.read / approval.decide / execution.run / recovery.authorize；
# - 输出同时包含 allow / reason / disposition (deny | auto | require_approval) /
#   required_capabilities / constraints。
# ---------------------------------------------------------------------------

default allow := false

default disposition := "deny"

default reason := "role_not_permitted"

default required_capabilities := []

default constraints := {}

_known_roles := {
	"admin",
	"intern",
	"employee",
	"team_lead",
	"hr",
	"finance",
	"security_admin",
	"system_executor",
}

# P6 intake is not a tool grant. Directory scope is resolved by the server.
_role_permits if {
	input.action in {"personnel.request", "personnel.read"}
	input.context.target_id == input.user.id
	some role in _user_roles
	role in {"employee", "team_lead", "hr", "finance", "security_admin"}
}

_role_permits if {
	input.action in {"personnel.request", "personnel.read", "personnel.assign"}
	_inventory_scope
	some role in _user_roles
	role in {"team_lead", "hr"}
}

_role_permits if {
	input.action == "personnel.read"
	_inventory_scope
	some role in _user_roles
	role in {"security_admin", "finance"}
}

_role_permits if {
	input.action == "personnel.hr_confirm"
	_inventory_scope
	"hr" in _user_roles
}

_role_permits if {
	input.action == "personnel.handover_review"
	_inventory_scope
	"team_lead" in _user_roles
}

_role_permits if {
	input.action == "personnel.role_change_review"
	_inventory_scope
	"team_lead" in _user_roles
}

_role_permits if {
	input.action == "personnel.prepare"
	_inventory_scope
	"finance" in _user_roles
	"security_admin" in _user_roles
}

_role_permits if {
	input.action == "personnel.expiry_authorize"
	_inventory_scope
	"security_admin" in _user_roles
}

_user_roles contains r if {
	r := input.user.role
	r in _known_roles
}

_user_roles contains r if {
	some r in input.user.roles
	r in _known_roles
}

_user_capabilities contains c if {
	some c in input.user.capabilities
	is_string(c)
}

_valid_action if {
	regex.match(`^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$`, input.action)
}

_user_inactive if {
	input.user.active == false
}

# 提权动作只有 admin 或具备高危安全审批/受限服务授权时才可处理，申请侧绝不允许自提权。
_self_escalation if {
	input.action == "admin.grant"
	not "admin" in _user_roles
	not _service_grant_valid
}

# 自审批硬性禁止：哪怕一人拥有多个角色（如 employee + team_lead + finance），也不能批自己的单。
_self_approval if {
	input.action == "approval.decide"
	is_string(input.user.id)
	is_string(input.context.requester_id)
	input.user.id == input.context.requester_id
}

# 多关口独立签字：同一人不能通过切换角色在多个关口重复签字。
# 同关口幂等重放（同一签字人、同一 operation_id 重试 / 崩溃后续跑）不是第二次签字，
# 当前关口签字放在 decided_by，prior_approvers 只包含之前关口；
# idempotent_replay 不豁免此前关口的职责分离规则。
_idempotent_replay if {
	input.context.idempotent_replay == true
}

_duplicate_approver if {
	input.action == "approval.decide"
	is_string(input.user.id)
	some prev in input.context.prior_approvers
	prev == input.user.id
}

# 重放必须由原签字人本人发起，且原决定确实存在；否则视为冒名重放。
_replay_actor_mismatch if {
	_idempotent_replay
	input.action == "approval.decide"
	is_string(input.context.decided_by)
	input.user.id != input.context.decided_by
}

_replay_actor_mismatch if {
	_idempotent_replay
	input.action == "approval.decide"
	not is_string(input.context.decided_by)
}

# 导师只是组织辅导关系，不能自动变成审批权。
_mentor_only_approver if {
	input.action == "approval.decide"
	input.context.is_mentor_only == true
}

_business_type := input.context.business_type if {
	is_string(input.context.business_type)
} else := "onboarding"

_threshold_cents := input.context.threshold_cents if {
	is_number(input.context.threshold_cents)
	input.context.threshold_cents >= 0
} else := 500000

_amount_cents := input.context.amount_cents if {
	is_number(input.context.amount_cents)
	input.context.amount_cents >= 0
} else := 0

_high_amount if {
	_amount_cents >= _threshold_cents
}

# 计划里是否含真实资金动作（含入职内嵌席位采购）。
_financial_plan if {
	_amount_cents > 0
}

_financial_plan if {
	_business_type == "procurement"
}

_financial_plan if {
	_business_type == "onboarding_with_procurement"
}

# HR 不能批准财务付款或采购订单。
_hr_finance_violation if {
	input.action == "approval.decide"
	"hr" in _user_roles
	not "finance" in _user_roles
	not "admin" in _user_roles
	_financial_plan
}

# 系统安全管理员不能凭技术角色批准采购；含资金的入职计划同样适用。
_security_procurement_violation if {
	input.action == "approval.decide"
	"security_admin" in _user_roles
	not "finance" in _user_roles
	not "team_lead" in _user_roles
	not "admin" in _user_roles
	_financial_plan
}

# 部门主管不能越部门查看或审批他人的申请。
_ManagedDepts contains d if {
	some d in input.user.managed_departments
}

_ManagedDepts contains d if {
	some d in input.context.managed_departments
}

_ManagedDepts contains d if {
	d := input.user.department_id
	is_string(d)
}

_out_of_department_scope if {
	input.action in {"approval.decide", "approval.read", "request.read"}
	not "admin" in _user_roles
	is_string(input.context.target_department)
	input.context.target_department != ""
	"team_lead" in _user_roles
	not "hr" in _user_roles
	not "finance" in _user_roles
	not "security_admin" in _user_roles
	not input.context.target_department in _ManagedDepts
	input.user.id != input.context.requester_id
}

# 高额采购（>= threshold_cents，默认 500000 分即 5000 元整）必须具备高额审批能力且额度足够。
# 注意：判断依据是“计划里有没有真实资金动作”，而不是顶层业务名称；
# 入职内嵌席位采购同样受此约束，不能由安全角色或普通主管签字放行。
_high_amount_capability_missing if {
	input.action == "approval.decide"
	_financial_plan
	_high_amount
	not _procurement_business_confirmation
	not "admin" in _user_roles
	not "procurement.approve_high_amount" in _user_capabilities
}

_high_amount_limit_exceeded if {
	input.action == "approval.decide"
	_financial_plan
	_high_amount
	not _procurement_business_confirmation
	not "admin" in _user_roles
	"procurement.approve_high_amount" in _user_capabilities
	limit := object.get(input.user, "approval_limit_cents", 0)
	limit < _amount_cents
}

# 高额资金计划必须由具备财务职责的人批准；低额（< threshold_cents）仍可由合格主管审批，
# 但不能由安全管理员或 HR 借技术/人事角色签字。
_finance_required if {
	input.action == "approval.decide"
	_financial_plan
	_high_amount
	not _procurement_business_confirmation
}

# This signature approves business necessity only. Its stage has no payment steps.
_procurement_business_confirmation if {
	input.context.business_type == "procurement"
	input.context.gate_id == "procurement"
	input.context.required_capabilities == ["team_lead.approve"]
}

_finance_role_missing if {
	_finance_required
	not "admin" in _user_roles
	not "finance" in _user_roles
}

_whole_plan_role_missing if {
	input.action == "approval.decide"
	not "admin" in _user_roles
	_business_type == "onboarding_with_procurement"
	not "team_lead" in _user_roles
}

# A trusted staged procurement finance gate signs separately from the lead.
_procurement_finance_confirmation if {
	input.context.business_type == "procurement"
	input.context.gate_id == "finance"
	input.context.required_capabilities == ["finance.approve"]
	input.context.candidate_eligible == true
	"finance" in _user_roles
}

_whole_plan_role_missing if {
	input.action == "approval.decide"
	not "admin" in _user_roles
	_financial_plan
	not _high_amount
	not _procurement_finance_confirmation
	not "team_lead" in _user_roles
}

_whole_plan_role_missing if {
	input.action == "approval.decide"
	input.context.requires_security == true
	not "admin" in _user_roles
	not "security_admin" in _user_roles
}

# 缺少合格主管或高额审批人时，显式待指派，禁止自动降级放行。
_approver_unassigned if {
	input.action == "approval.decide"
	input.context.has_qualified_approver == false
}

# 受限服务执行凭证校验：必须绑定租户、请求、计划哈希与动作白名单，
# 并且必须仍在有效期内（授权本身不因重启而自动续期）。
_service_grant_valid if {
	"system_executor" in _user_roles
	grant := input.context.service_grant
	is_object(grant)
	grant.tenant == input.user.tenant
	is_string(grant.request_id)
	grant.request_id != ""
	is_string(grant.plan_hash)
	grant.plan_hash != ""
	grant.plan_hash == input.context.plan_hash
	some allowed_op in grant.allowed_operations
	allowed_op == input.action

	# 时间有效性：OPA 用 `time.now_ns()` 判定，不接受客户端传入的“当前时间”。
	grant_expiry_ns := time.parse_rfc3339_ns(grant.expires_at)
	grant_expiry_ns > time.now_ns()
	time.parse_rfc3339_ns(grant.issued_at) <= time.now_ns()
}

# 规划模式（plan_mode == true）：判断申请是否允许形成受控审批计划，而非直接赋予员工底层写权限。
_plan_request if {
	input.context.plan_mode == true
}

_plannable_roles := {"admin", "team_lead", "employee", "hr", "finance", "security_admin"}

_plannable_actions := {
	"identity.create_user",
	"identity.create_mailbox",
	"code.invite_member",
	"ticket.create_ticket",
	"ticket.assign_tickets",
	"money.create_order",
	"money.bind_seat",
}

_plan_permits if {
	_plan_request
	_valid_action
	some r in _user_roles
	r in _plannable_roles
	input.action in _plannable_actions
	not _self_escalation
}

# 角色 -> 直接允许的动作前缀集合（非规划模式）。
# 注意：employee 不拥有 identity.* / code.* / money.* 的直接写权限，只能发起申请（request/approval.create）。
_role_action_prefixes := {
	"admin": {"admin", "identity", "code", "ticket", "money", "approval", "request", "execution", "recovery", "memory", "organization", "trace", "policy", "eval"},
	"team_lead": {"code", "ticket", "memory", "policy", "eval"},
	"employee": {"ticket", "memory", "policy"},
	"hr": {"memory", "policy"},
	"finance": {"memory", "policy"},
	"security_admin": {"memory", "policy", "eval"},
	"intern": set(),
	"system_executor": set(),
}

# 细粒度业务动作白名单（按职责分离，不给整个命名空间前缀）
_role_exact_actions := {
	"team_lead": {
		"request.create",
		"request.read",
		"approval.create",
		"approval.read",
		"approval.decide",
		"approval.execute",
		"execution.run",
		"organization.read",
		"trace.read",
	},
	"employee": {
		"request.create",
		"request.read",
		"approval.create",
		"approval.read",
		"organization.read",
		"trace.read",
	},
	"intern": {
		"request.read",
		"approval.read",
		"policy.read",
		"trace.read",
	},
	"hr": {
		"request.create",
		"request.read",
		"approval.create",
		"approval.read",
		"approval.decide",
		"organization.read",
		"organization.write",
		"trace.read",
	},
	"finance": {
		"request.create",
		"request.read",
		"approval.create",
		"approval.read",
		"approval.decide",
		"organization.read",
		"trace.read",
	},
	"security_admin": {
		"request.create",
		"request.read",
		"approval.create",
		"approval.read",
		"approval.decide",
		"approval.execute",
		"approval.reconcile",
		"approval.resolve",
		"execution.run",
		"recovery.authorize",
		"organization.read",
		"trace.read",
		"trace.read_all",
	},
}

_role_permits if {
	not _plan_request
	_valid_action
	some r in _user_roles
	some prefix in _role_action_prefixes[r]
	startswith(input.action, concat("", [prefix, "."]))
	not _restricted_namespace_write(r, input.action)
}

_role_permits if {
	not _plan_request
	_valid_action
	some r in _user_roles
	input.action in _role_exact_actions[r]
}

_expensive_actions := {
	"money.create_order", "money.bind_seat", "money.refund", "money.unbind_seat",
	"money.rebind_seat", "money.restore_asset",
}

# P7: a signed provider call already names the exact operation, but spending must
# also stay inside the money namespace and be one of the named actions. This makes
# "the service identity can spend" an explicit, enumerable decision.
_money_grant_valid if {
	_service_grant_valid
	input.action in _expensive_actions
	grant := input.context.service_grant
	some allowed_op in grant.allowed_operations
	allowed_op == input.action
}

# Budget and journal reads are finance-scoped. A lead may see the department
# summary through the CaseFlow API, which enforces its own scope; the supplier
# endpoint itself stays admin/auditor only.
_role_permits if {
	not _plan_request
	_valid_action
	"finance" in _user_roles
	input.action == "money.read_ledger"
	"inventory.finance" in _user_capabilities
}

_seat_refund_step_valid(step, grant) if {
	binding := step.seat_refund
	grant.plan_version == 2
	grant.gate_id == "finance"
	is_string(binding.case_id)
	binding.case_id != ""
	regex.match(`^[0-9a-f]{64}$`, binding.proof_digest)
	binding.arguments_digest == step.arguments_digest
	binding.policy == "seat_refund_b1"
	not binding.review_id
}

_seat_refund_step_valid(step, grant) if {
	binding := step.seat_refund
	grant.plan_version == 2
	grant.gate_id == "finance"
	is_string(binding.case_id)
	binding.case_id != ""
	regex.match(`^[0-9a-f]{64}$`, binding.proof_digest)
	binding.arguments_digest == step.arguments_digest
	binding.policy == "seat_refund_b2"
	is_string(binding.review_id)
	binding.review_id != ""
	is_string(binding.decision_actor)
	binding.decision_actor != ""
	binding.decision_actor != grant.authorized_by
}

_hard_deny if {
	input.action == "money.refund"
	grant := input.context.service_grant
	some _, step in grant.steps
	step.operation == "money.refund"
	step.seat_refund
	not _seat_refund_step_valid(step, grant)
}

# Manual financial determination is not execution permission.
_manual_review_eligible if {
	"finance" in _user_roles
	"procurement.approve_high_amount" in _user_capabilities
	input.user.id == input.context.target_id
	input.user.id != input.context.requester_id
	not input.user.id in input.context.prior_approvers
	is_number(input.context.amount_cents)
	input.context.amount_cents >= 0
	input.user.approval_limit_cents >= input.context.amount_cents
}

_role_permits if {
	input.action == "procurement.manual_review.resolve"
	_manual_review_eligible
}

_hard_deny if {
	input.action == "procurement.manual_review.resolve"
	not _manual_review_eligible
}

# A system_executor may spend only through _money_grant_valid, never by role alone.
_hard_deny if {
	"system_executor" in _user_roles
	input.action in _expensive_actions
	not _money_grant_valid
}

_role_permits if {
	not _plan_request
	_valid_action
	"finance" in _user_roles
	input.action == "finance.policy.manage"
	"finance.policy.manage" in _user_capabilities
}

_role_permits if {
	not _plan_request
	_valid_action
	_service_grant_valid
}

# 预演资格与总账可行性反馈分离；服务端签发与供应方复核均调用。
_preview_scope if {
	input.context.requester_id == input.user.id
	input.resource.department_id == input.context.target_department
	input.context.target_department in input.context.managed_departments
	is_string(input.context.plan_hash)
	input.context.plan_hash != ""
}

_role_permits if {
	not _plan_request
	input.action == "preview.authorize"
	_preview_scope
	some r in _user_roles
	r in _plannable_roles
}

_role_permits if {
	not _plan_request
	input.action == "preview.finance"
	_preview_scope
	some r in _user_roles
	r in {"finance", "admin"}
	"finance.preview_balance" in _user_capabilities
}

# policy.* 命名空间对非 admin 只开放 policy.read，禁止借前缀写入 policy.write。
_inventory_scope if {
	input.context.requester_id == input.user.id
	is_string(input.context.target_id)
	input.resource.department_id == input.context.target_department
	input.context.target_department in input.context.managed_departments
}

_inventory_system_permitted if {
	input.context.target_id == input.user.id
	some r in _user_roles
	r != "system_executor"
}

_inventory_system_permitted if {
	some r in _user_roles
	r in {"team_lead", "admin"}
}

_inventory_system_permitted if {
	"hr" in _user_roles
	input.context.inventory_system == "identity"
}

_inventory_system_permitted if {
	"security_admin" in _user_roles
	input.context.inventory_system in {"identity", "code", "ticket"}
}

_inventory_system_permitted if {
	"finance" in _user_roles
	input.context.inventory_system == "money"
}

_role_permits if {
	input.action == "inventory.read"
	_inventory_scope
	_inventory_system_permitted
}

# The target picker/aggregate authorization has no system; individual pages do.
_role_permits if {
	input.action == "inventory.read"
	_inventory_scope
	not input.context.inventory_system
	some r in _user_roles
	r in {"intern", "employee", "team_lead", "hr", "finance", "security_admin", "admin"}
}

_role_permits if {
	input.action == "inventory.finance"
	_inventory_scope
	some r in _user_roles
	r in {"finance", "admin"}
	"finance.preview_balance" in _user_capabilities
}

_role_permits if {
	input.action == "assets.manage"
	_inventory_scope
	"assets.manage" in _user_capabilities
	some r in _user_roles
	r in {"security_admin", "admin"}
}

_restricted_namespace_write(role, action) if {
	role != "admin"
	startswith(action, "policy.")
	action != "policy.read"
}

# trace.* 命名空间对非 admin/security_admin 只开放 trace.read。
_restricted_namespace_write(role, action) if {
	not role in {"admin", "security_admin"}
	startswith(action, "trace.")
	action != "trace.read"
}

_hard_deny if _user_inactive

_hard_deny if _self_escalation

_hard_deny if _self_approval

_hard_deny if _duplicate_approver

_hard_deny if _replay_actor_mismatch

_hard_deny if _mentor_only_approver

_hard_deny if _hr_finance_violation

_hard_deny if _security_procurement_violation

_hard_deny if _finance_role_missing

_hard_deny if _whole_plan_role_missing

_hard_deny if _out_of_department_scope

_hard_deny if _high_amount_capability_missing

_hard_deny if _high_amount_limit_exceeded

_hard_deny if _approver_unassigned

# P2: stage capability is derived from trusted routing, never from client input.
_stage_role_valid if {
	input.context.gate_id == "foundation"
	input.context.required_capabilities == ["team_lead.approve"]
	"team_lead" in _user_roles
	input.context.candidate_eligible == true
}

_stage_role_valid if {
	input.context.gate_id in {"access", "identity", "new_access"}
	input.context.required_capabilities == ["security_admin.approve"]
	"security_admin" in _user_roles
	input.context.candidate_eligible == true
}

_stage_role_valid if {
	input.context.gate_id in {"access", "finance"}
	input.context.required_capabilities == ["finance.approve"]
	"finance" in _user_roles
	input.context.candidate_eligible == true
}

_stage_role_valid if {
	input.context.gate_id == "access"
	input.context.required_capabilities == ["team_lead.approve"]
	"team_lead" in _user_roles
	input.context.candidate_eligible == true
}

# P7: the low-amount procurement gate is a department-lead signature. It is not
# `foundation` (no onboarding context) and must not accept finance/security as a
# substitute, so it gets its own rule rather than broadening gate_id="access".
_stage_role_valid if {
	input.context.gate_id == "procurement"
	input.context.required_capabilities == ["team_lead.approve"]
	input.context.business_type == "procurement"
	"team_lead" in _user_roles
	input.context.candidate_eligible == true
}

_stage_role_missing if {
	input.action == "approval.decide"
	is_string(input.context.gate_id)
	not _stage_role_valid
}

_hard_deny if _stage_role_missing

# New asset writes are stage-only even when presented with a legacy service grant.
_asset_actions := {
	"code.transfer_owner", "ticket.transfer_assignee", "code.revoke_member",
	"code.adjust_permission", "code.grant_member", "money.unbind_seat", "money.rebind_seat",
	"identity.soft_disable", "identity.restore_asset", "code.restore_asset",
	"ticket.restore_asset", "money.restore_asset",
}

_asset_stage_valid if {
	_service_grant_valid
	g := input.context.service_grant
	g.plan_version == 2
	g.gate_id == g.stage_id
	g.gate_id in {"foundation", "access"}
	is_string(g.contract_digest)
	g.contract_digest != ""
	some sid, step in g.steps
	step.operation == input.action
	b := g.resource_bindings[sid]
	is_string(b.resource_id)
	is_string(b.expected_version)
	is_string(b.snapshot_id)
	input.action in {"code.transfer_owner", "ticket.transfer_assignee"}
	g.gate_id == "foundation"
}

_asset_stage_valid if {
	_service_grant_valid
	g := input.context.service_grant
	g.plan_version == 2
	g.gate_id == "access"
	g.stage_id == "access"
	is_string(g.contract_digest)
	g.contract_digest != ""
	not input.action in {"code.transfer_owner", "ticket.transfer_assignee", "code.grant_member"}
	some sid, step in g.steps
	step.operation == input.action
	b := g.resource_bindings[sid]
	is_string(b.resource_id)
	is_string(b.expected_version)
	is_string(b.snapshot_id)
}

# P4 uses the same bounded P2 grant; financial and final identity gates are distinct.
_asset_stage_valid if {
	_service_grant_valid
	g := input.context.service_grant
	g.plan_version == 2
	g.gate_id == "new_access"
	g.stage_id == "new_access"
	is_string(g.contract_digest)
	g.contract_digest != ""
	input.action == "code.grant_member"
	some sid, step in g.steps
	step.operation == input.action
	b := g.resource_bindings[sid]
	is_string(b.resource_id)
	is_string(b.expected_version)
	is_string(b.snapshot_id)
}

_asset_stage_valid if {
	_service_grant_valid
	g := input.context.service_grant
	g.plan_version == 2
	g.gate_id == g.stage_id
	g.gate_id in {"finance", "identity"}
	is_string(g.contract_digest)
	g.contract_digest != ""
	some sid, step in g.steps
	step.operation == input.action
	b := g.resource_bindings[sid]
	is_string(b.resource_id)
	is_string(b.expected_version)
	is_string(b.snapshot_id)
	[g.gate_id, input.action] in {
		["finance", "money.unbind_seat"], ["finance", "money.rebind_seat"],
		["finance", "money.restore_asset"], ["identity", "identity.soft_disable"],
	}
}

_hard_deny if {
	input.action in _asset_actions
	not _asset_stage_valid
	not _legacy_seat_compensation_valid
}

# This name already represented the legacy Saga undo of money.bind_seat.
# Both callers construct this context after validating the source journal/key;
# the provider still verifies the original successful receipt and before-image.
# It does not authorize the new asset MCP tool, which independently requires v2.
_legacy_seat_compensation_valid if {
	input.action == "money.unbind_seat"
	_service_grant_valid
	g := input.context.service_grant
	object.get(g, "plan_version", 1) == 1
	sid := input.context.compensation_source_step_id
	g.steps[sid].operation == "money.bind_seat"
	is_string(input.context.compensation_source_key)
	input.context.compensation_source_key != ""
}

allow if {
	not _hard_deny
	_role_permits
}

allow if {
	not _hard_deny
	_plan_permits
}

disposition := "deny" if not allow

disposition := "require_approval" if {
	allow
	_plan_permits
}

disposition := "auto" if {
	allow
	not _plan_permits
}

# 可解释拒绝与放行原因（按优先级互斥）
reason := "subject_inactive" if {
	_user_inactive
} else := "self_escalation_forbidden" if {
	_self_escalation
} else := "self_approval_forbidden" if {
	_self_approval
} else := "duplicate_approver_forbidden" if {
	_duplicate_approver
} else := "replay_actor_mismatch" if {
	_replay_actor_mismatch
} else := "mentor_not_approver" if {
	_mentor_only_approver
} else := "hr_cannot_approve_finance" if {
	_hr_finance_violation
} else := "security_admin_cannot_approve_procurement" if {
	_security_procurement_violation
} else := "finance_approval_required" if {
	_finance_role_missing
} else := "whole_plan_approval_roles_required" if {
	_whole_plan_role_missing
} else := "out_of_department_scope" if {
	_out_of_department_scope
} else := "high_amount_capability_required" if {
	_high_amount_capability_missing
} else := "approval_limit_exceeded" if {
	_high_amount_limit_exceeded
} else := "approver_unassigned" if {
	_approver_unassigned
} else := "stage_capability_or_scope_missing" if {
	_stage_role_missing
} else := "allowed_by_service_grant" if {
	allow
	_service_grant_valid
} else := "requires_approval_gate" if {
	allow
	_plan_permits
} else := "allowed_by_role" if {
	allow
} else := "role_not_permitted"

required_capabilities := ["hr.confirm", "team_lead.approve", "security_admin.approve"] if {
	_plan_permits
	input.context.risk == "high"
} else := ["team_lead.approve", "procurement.approve_high_amount"] if {
	_plan_permits
	_high_amount
} else := ["team_lead.approve"] if {
	_plan_permits
} else := ["procurement.approve_high_amount"] if {
	input.action == "approval.decide"
	_financial_plan
	_high_amount
} else := ["finance.approve"] if {
	input.action == "approval.decide"
	_financial_plan
} else := []

constraints := {
	"scope": "department_or_self",
	"threshold_cents": _threshold_cents,
	"high_amount": _high_amount,
} if {
	_amount_cents > 0
} else := {"scope": "department_or_self"} if {
	not "admin" in _user_roles
} else := {"scope": "tenant_all"}

# 对外只暴露这一个对象：/v1/data/caseflow/authz/decision
decision := {
	"allow": allow,
	"reason": reason,
	"disposition": disposition,
	"required_capabilities": required_capabilities,
	"constraints": constraints,
}
