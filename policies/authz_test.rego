package caseflow.authz_test

import data.caseflow.authz
import rego.v1

test_manual_review_requires_independent_assigned_finance if {
	user := {"id": "fin", "role": "finance", "capabilities": ["procurement.approve_high_amount"], "approval_limit_cents": 5500}
	ctx := {"requester_id": "emp", "target_id": "fin", "prior_approvers": ["buyer"], "amount_cents": 5500}
	query := {"user": user, "action": "procurement.manual_review.resolve", "context": ctx}
	authz.allow with input as query
	every update in [{"role": "team_lead"}, {"capabilities": []}, {"approval_limit_cents": 5499}, {"active": false}] {
		not authz.allow with input as object.union(query, {"user": object.union(user, update)})
	}
	every update in [{"target_id": "other"}, {"requester_id": "fin"}, {"prior_approvers": ["fin"]}] {
		not authz.allow with input as object.union(query, {"context": object.union(ctx, update)})
	}
}

_stage_context(gate, capability) := {
	"requester_id": "employee", "gate_id": gate,
	"required_capabilities": [capability], "candidate_eligible": true,
	"target_department": "front", "managed_departments": ["front"],
}

test_stage_gates_require_distinct_business_roles if {
	authz.allow with input as {
		"user": {"id": "lead", "role": "team_lead"},
		"action": "approval.decide", "context": _stage_context("foundation", "team_lead.approve"),
	}
	authz.allow with input as {
		"user": {"id": "security", "role": "security_admin"},
		"action": "approval.decide", "context": _stage_context("access", "security_admin.approve"),
	}
	every role in ["employee", "hr", "finance", "admin"] {
		not authz.allow with input as {
			"user": {"id": "other", "role": role},
			"action": "approval.decide", "context": _stage_context("access", "security_admin.approve"),
		}
	}
}

test_small_procurement_finance_stage_only if {
	user := {"id": "fin", "role": "finance"}
	context := object.union(_stage_context("finance", "finance.approve"), {"business_type": "procurement", "amount_cents": 4800})
	query := {"user": user, "action": "approval.decide", "context": context}
	authz.allow with input as query
	every update in [{"business_type": "onboarding_with_procurement"}, {"gate_id": "access"}, {"required_capabilities": ["team_lead.approve"]}, {"candidate_eligible": false}, {"has_qualified_approver": false}, {"requester_id": "fin"}, {"prior_approvers": ["fin"]}, {"requires_security": true}] {
		not authz.allow with input as object.union(query, {"context": object.union(context, update)})
	}
	not authz.allow with input as {"user": user, "action": "approval.decide", "context": {"business_type": "procurement", "amount_cents": 4800}}
	not authz.allow with input as object.union(query, {"user": {"id": "employee", "role": "employee"}})
}

test_b2_refund_binding_allows_determining_finance_and_requires_distinct_authorizer if {
	digest := "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	binding := {"case_id": "case", "review_id": "review", "policy": "seat_refund_b2", "proof_digest": digest, "arguments_digest": digest, "decision_actor": "fin"}
	step := {"operation": "money.refund", "arguments_digest": digest, "seat_refund": binding}
	grant := {"tenant": "tenant", "request_id": "refund", "plan_hash": "hash", "plan_version": 2, "gate_id": "finance", "approved_by": "fin", "authorized_by": "lead", "allowed_operations": ["money.refund"], "issued_at": "2020-01-01T00:00:00Z", "expires_at": "2099-01-01T00:00:00Z", "steps": [step]}
	query := {"user": {"id": "service", "role": "system_executor", "tenant": "tenant"}, "action": "money.refund", "context": {"plan_hash": "hash", "service_grant": grant}}
	authz.allow with input as query
	every update in [{"authorized_by": "fin"}, {"gate_id": "procurement"}] {
		not authz.allow with input as object.union(query, {"context": {"plan_hash": "hash", "service_grant": object.union(grant, update)}})
	}
}

test_stage_scope_and_cross_gate_signer_are_hard_denials if {
	context := _stage_context("access", "security_admin.approve")
	every update in [{"candidate_eligible": false}, {"prior_approvers": ["security"]}, {"requester_id": "security"}] {
		not authz.allow with input as {
			"user": {"id": "security", "role": "security_admin"},
			"action": "approval.decide", "context": object.union(context, update),
		}
	}
}

test_unknown_gate_or_capability_does_not_use_role_prefix if {
	every context in [_stage_context("future", "security_admin.approve"), _stage_context("foundation", "security_admin.approve")] {
		not authz.allow with input as {
			"user": {"id": "admin", "role": "admin"},
			"action": "approval.decide", "context": context,
		}
	}
}

_preview_context := {"requester_id": "u", "target_department": "front", "managed_departments": ["front"], "plan_hash": "preview-hash"}

test_preview_qualification_is_separate_from_execution if {
	every role in ["employee", "team_lead", "hr", "finance", "security_admin", "admin"] {
		authz.allow with input as {
			"user": {"id": "u", "role": role}, "action": "preview.authorize",
			"resource": {"department_id": "front"}, "context": _preview_context,
		}
	}
	every role in ["intern", "system_executor"] {
		not authz.allow with input as {
			"user": {"id": "u", "role": role}, "action": "preview.authorize",
			"resource": {"department_id": "front"}, "context": _preview_context,
		}
	}
}

test_preview_requires_current_scope_and_subject if {
	every context in [object.union(_preview_context, {"managed_departments": []}), object.union(_preview_context, {"requester_id": "other"}), object.union(_preview_context, {"plan_hash": ""})] {
		not authz.allow with input as {
			"user": {"id": "u", "role": "employee"}, "action": "preview.authorize",
			"resource": {"department_id": "front"}, "context": context,
		}
	}
	not authz.allow with input as {
		"user": {"id": "u", "role": "employee", "active": false}, "action": "preview.authorize",
		"resource": {"department_id": "front"}, "context": _preview_context,
	}
}

test_preview_financial_feedback_needs_role_and_explicit_capability if {
	every role in ["employee", "team_lead", "hr", "security_admin", "system_executor"] {
		not authz.allow with input as {
			"user": {"id": "u", "role": role, "capabilities": ["finance.preview_balance"]}, "action": "preview.finance",
			"resource": {"department_id": "front"}, "context": _preview_context,
		}
	}
	every role in ["finance", "admin"] {
		not authz.allow with input as {
			"user": {"id": "u", "role": role}, "action": "preview.finance",
			"resource": {"department_id": "front"}, "context": _preview_context,
		}
		authz.allow with input as {
			"user": {"id": "u", "role": role, "capabilities": ["finance.preview_balance"]}, "action": "preview.finance",
			"resource": {"department_id": "front"}, "context": _preview_context,
		}
	}
}

# opa test policies/ -v    ← CI 里跑这一条
# P1 角色、三层权限、职责分离与受限服务授权单测。

test_trace_read_scopes if {
	every role in ["admin", "employee", "team_lead", "hr", "finance", "security_admin", "intern"] {
		authz.allow with input as {"user": {"role": role}, "action": "trace.read"}
	}
	every role in ["admin", "security_admin"] {
		authz.allow with input as {"user": {"role": role}, "action": "trace.read_all"}
	}
	every role in ["employee", "team_lead", "hr", "finance", "intern"] {
		not authz.allow with input as {"user": {"role": role}, "action": "trace.read_all"}
	}
}

test_employee_can_create_request_but_cannot_direct_write_tools if {
	every action in ["request.create", "approval.create", "request.read", "approval.read"] {
		authz.allow with input as {"user": {"id": "u_emp", "role": "employee"}, "action": action}
	}
	every tool_action in ["identity.create_user", "identity.create_mailbox", "code.invite_member", "money.create_order", "money.bind_seat", "approval.decide", "approval.execute", "execution.run", "recovery.authorize"] {
		not authz.allow with input as {"user": {"id": "u_emp", "role": "employee"}, "action": tool_action}
		authz.disposition == "deny" with input as {"user": {"id": "u_emp", "role": "employee"}, "action": tool_action}
	}
}

test_employee_plan_mode_requires_approval_but_forbids_admin_escalation if {
	every tool_action in ["identity.create_user", "identity.create_mailbox", "code.invite_member", "ticket.create_ticket", "money.create_order"] {
		authz.allow with input as {
			"user": {"id": "u_emp", "role": "employee"},
			"action": tool_action,
			"context": {"plan_mode": true},
		}
		authz.disposition == "require_approval" with input as {
			"user": {"id": "u_emp", "role": "employee"},
			"action": tool_action,
			"context": {"plan_mode": true},
		}
		authz.reason == "requires_approval_gate" with input as {
			"user": {"id": "u_emp", "role": "employee"},
			"action": tool_action,
			"context": {"plan_mode": true},
		}
	}
	not authz.allow with input as {
		"user": {"id": "u_emp", "role": "employee"},
		"action": "admin.grant",
		"context": {"plan_mode": true},
	}
	authz.reason == "self_escalation_forbidden" with input as {
		"user": {"id": "u_emp", "role": "employee"},
		"action": "admin.grant",
		"context": {"plan_mode": true},
	}
}

test_team_lead_department_scope_and_review_rights if {
	authz.allow with input as {
		"user": {"id": "u_lead", "role": "team_lead", "managed_departments": ["frontend"]},
		"action": "approval.decide",
		"context": {"requester_id": "u_emp", "target_department": "frontend"},
	}
	not authz.allow with input as {
		"user": {"id": "u_lead", "role": "team_lead", "managed_departments": ["frontend"]},
		"action": "approval.decide",
		"context": {"requester_id": "u_emp", "target_department": "backend"},
	}
	authz.reason == "out_of_department_scope" with input as {
		"user": {"id": "u_lead", "role": "team_lead", "managed_departments": ["frontend"]},
		"action": "approval.decide",
		"context": {"requester_id": "u_emp", "target_department": "backend"},
	}
}

test_role_change_review_is_bound_to_reviewers_department if {
	authz.allow with input as {
		"user": {"id": "source_lead", "role": "team_lead"},
		"action": "personnel.role_change_review",
		"resource": {"department_id": "source"},
		"context": {
			"requester_id": "source_lead",
			"target_id": "employee",
			"target_department": "source",
			"managed_departments": ["source"],
		},
	}
	not authz.allow with input as {
		"user": {"id": "source_lead", "role": "team_lead"},
		"action": "personnel.role_change_review",
		"resource": {"department_id": "destination"},
		"context": {
			"requester_id": "source_lead",
			"target_id": "employee",
			"target_department": "destination",
			"managed_departments": ["source"],
		},
	}
}

test_self_approval_forbidden_even_with_multiple_roles if {
	not authz.allow with input as {
		"user": {
			"id": "u_multi",
			"role": "team_lead",
			"roles": ["employee", "team_lead", "finance", "admin"],
		},
		"action": "approval.decide",
		"context": {"requester_id": "u_multi", "target_department": "frontend"},
	}
	authz.reason == "self_approval_forbidden" with input as {
		"user": {
			"id": "u_multi",
			"role": "team_lead",
			"roles": ["employee", "team_lead", "finance", "admin"],
		},
		"action": "approval.decide",
		"context": {"requester_id": "u_multi", "target_department": "frontend"},
	}
}

test_duplicate_approver_and_mentor_only_forbidden if {
	not authz.allow with input as {
		"user": {"id": "u_lead", "role": "finance", "roles": ["team_lead", "finance"]},
		"action": "approval.decide",
		"context": {"requester_id": "u_emp", "prior_approvers": ["u_lead"]},
	}
	authz.reason == "duplicate_approver_forbidden" with input as {
		"user": {"id": "u_lead", "role": "finance", "roles": ["team_lead", "finance"]},
		"action": "approval.decide",
		"context": {"requester_id": "u_emp", "prior_approvers": ["u_lead"]},
	}

	not authz.allow with input as {
		"user": {"id": "u_mentor", "role": "team_lead"},
		"action": "approval.decide",
		"context": {"requester_id": "u_emp", "is_mentor_only": true},
	}
	authz.reason == "mentor_not_approver" with input as {
		"user": {"id": "u_mentor", "role": "team_lead"},
		"action": "approval.decide",
		"context": {"requester_id": "u_emp", "is_mentor_only": true},
	}
}

test_hr_and_security_admin_separation_of_duties if {
	# HR 不能批准财务付款或采购
	not authz.allow with input as {
		"user": {"id": "u_hr", "role": "hr"},
		"action": "approval.decide",
		"context": {"requester_id": "u_emp", "business_type": "procurement", "amount_cents": 10000},
	}
	authz.reason == "hr_cannot_approve_finance" with input as {
		"user": {"id": "u_hr", "role": "hr"},
		"action": "approval.decide",
		"context": {"requester_id": "u_emp", "business_type": "procurement", "amount_cents": 10000},
	}
	not authz.allow with input as {
		"user": {"id": "u_hr", "role": "hr"},
		"action": "money.create_order",
	}

	# security_admin 不能凭技术角色批准采购
	not authz.allow with input as {
		"user": {"id": "u_sec", "role": "security_admin"},
		"action": "approval.decide",
		"context": {"requester_id": "u_emp", "business_type": "procurement", "amount_cents": 10000},
	}
	authz.reason == "security_admin_cannot_approve_procurement" with input as {
		"user": {"id": "u_sec", "role": "security_admin"},
		"action": "approval.decide",
		"context": {"requester_id": "u_emp", "business_type": "procurement", "amount_cents": 10000},
	}
}

test_procurement_threshold_and_limit_rules if {
	# 5000 元整（500000 分）归入高金额分支，普通主管或无高额能力的财务拒绝
	not authz.allow with input as {
		"user": {"id": "u_fin", "role": "finance"},
		"action": "approval.decide",
		"context": {"requester_id": "u_emp", "business_type": "procurement", "amount_cents": 500000},
	}
	authz.reason == "high_amount_capability_required" with input as {
		"user": {"id": "u_fin", "role": "finance"},
		"action": "approval.decide",
		"context": {"requester_id": "u_emp", "business_type": "procurement", "amount_cents": 500000},
	}

	# 有能力但额度不足拒绝
	not authz.allow with input as {
		"user": {
			"id": "u_fin_high",
			"role": "finance",
			"capabilities": ["procurement.approve_high_amount"],
			"approval_limit_cents": 499999,
		},
		"action": "approval.decide",
		"context": {"requester_id": "u_emp", "business_type": "procurement", "amount_cents": 500000},
	}
	authz.reason == "approval_limit_exceeded" with input as {
		"user": {
			"id": "u_fin_high",
			"role": "finance",
			"capabilities": ["procurement.approve_high_amount"],
			"approval_limit_cents": 499999,
		},
		"action": "approval.decide",
		"context": {"requester_id": "u_emp", "business_type": "procurement", "amount_cents": 500000},
	}

	# 有能力且额度足够放行
	authz.allow with input as {
		"user": {
			"id": "u_fin_high",
			"role": "finance",
			"capabilities": ["procurement.approve_high_amount"],
			"approval_limit_cents": 500000,
		},
		"action": "approval.decide",
		"context": {"requester_id": "u_emp", "business_type": "procurement", "amount_cents": 500000},
	}
}

test_inactive_user_and_unassigned_approver_denied if {
	not authz.allow with input as {
		"user": {"id": "u_revoked", "role": "team_lead", "active": false},
		"action": "approval.decide",
		"context": {"requester_id": "u_emp"},
	}
	authz.reason == "subject_inactive" with input as {
		"user": {"id": "u_revoked", "role": "team_lead", "active": false},
		"action": "approval.decide",
		"context": {"requester_id": "u_emp"},
	}

	not authz.allow with input as {
		"user": {"id": "u_lead", "role": "team_lead"},
		"action": "approval.decide",
		"context": {"requester_id": "u_emp", "has_qualified_approver": false},
	}
	authz.reason == "approver_unassigned" with input as {
		"user": {"id": "u_lead", "role": "team_lead"},
		"action": "approval.decide",
		"context": {"requester_id": "u_emp", "has_qualified_approver": false},
	}
}

_valid_grant := {
	"tenant": "acme",
	"request_id": "req-1",
	"plan_hash": "hash-1",
	"allowed_operations": ["identity.create_user", "identity.create_mailbox"],
	"issued_at": "2026-10-26T00:00:00Z",
	"expires_at": "2099-01-01T00:00:00Z",
}

_asset_test_grant(operation, gate) := object.union(_valid_grant, {
	"allowed_operations": [operation],
	"plan_version": 2,
	"gate_id": gate,
	"stage_id": gate,
	"contract_digest": "independent-asset-contract",
	"steps": {"asset_0": {"operation": operation, "arguments_digest": "frozen-argument-digest"}},
	"resource_bindings": {"asset_0": {
		"resource_id": "user_binding:seat-1",
		"expected_version": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
		"snapshot_id": "550e8400-e29b-41d4-a716-446655440000",
	}},
})

_asset_test_input(operation, grant) := {
	"user": {"id": "svc:executor", "role": "system_executor", "tenant": "acme"},
	"action": operation,
	"context": {"service_grant": grant, "plan_hash": "hash-1"},
}

test_seat_rebind_requires_the_bound_asset_stage_not_legacy_or_p7 if {
	operation := "money.rebind_seat"
	asset := _asset_test_grant(operation, "access")
	authz.allow with input as _asset_test_input(operation, asset)
	every invalid in [
		object.union(object.remove(asset, {"resource_bindings"}), {"resource_bindings": {}}),
		object.union(object.remove(_asset_test_grant(operation, "finance"), {"resource_bindings"}), {"resource_bindings": {}, "quote_bindings": {}}),
		object.union(_valid_grant, {"allowed_operations": [operation]}),
	] {
		not authz.allow with input as _asset_test_input(operation, invalid)
	}
}

test_general_asset_stage_keeps_two_gate_action_boundaries if {
	every entry in [["code.transfer_owner", "foundation", "access"], ["code.adjust_permission", "access", "foundation"]] {
		authz.allow with input as _asset_test_input(entry[0], _asset_test_grant(entry[0], entry[1]))
		not authz.allow with input as _asset_test_input(entry[0], _asset_test_grant(entry[0], entry[2]))
	}
}

_expired_grant := {
	"tenant": "acme",
	"request_id": "req-1",
	"plan_hash": "hash-1",
	"allowed_operations": ["identity.create_user"],
	"issued_at": "2026-10-26T00:00:00Z",
	"expires_at": "2026-10-26T02:00:00Z",
}

test_constrained_service_executor_requires_bound_grant if {
	authz.allow with input as {
		"user": {"id": "svc:executor", "role": "system_executor", "tenant": "acme"},
		"action": "identity.create_user",
		"context": {"service_grant": _valid_grant, "plan_hash": "hash-1"},
	}
	authz.reason == "allowed_by_service_grant" with input as {
		"user": {"id": "svc:executor", "role": "system_executor", "tenant": "acme"},
		"action": "identity.create_user",
		"context": {"service_grant": _valid_grant, "plan_hash": "hash-1"},
	}

	# 租户不匹配或动作不在已批准列表内一律拒绝
	not authz.allow with input as {
		"user": {"id": "svc:executor", "role": "system_executor", "tenant": "other"},
		"action": "identity.create_user",
		"context": {"service_grant": _valid_grant, "plan_hash": "hash-1"},
	}
	not authz.allow with input as {
		"user": {"id": "svc:executor", "role": "system_executor", "tenant": "acme"},
		"action": "money.create_order",
		"context": {"service_grant": _valid_grant, "plan_hash": "hash-1"},
	}
}

test_expired_service_grant_is_denied if {
	not authz.allow with input as {
		"user": {"id": "svc:executor", "role": "system_executor", "tenant": "acme"},
		"action": "identity.create_user",
		"context": {"service_grant": _expired_grant},
	}
}

test_admin_can_grant_admin if {
	authz.allow with input as {"user": {"id": "u_1", "role": "admin"}, "action": "admin.grant", "resource": {"type": "account"}}
}

test_team_lead_cannot_grant_admin if {
	not authz.allow with input as {"user": {"id": "u_2", "role": "team_lead"}, "action": "admin.grant", "resource": {"type": "account"}}
}

test_team_lead_can_invite_member if {
	authz.allow with input as {"user": {"id": "u_2", "role": "team_lead"}, "action": "code.invite_member", "resource": {"type": "repo"}}
}

test_intern_denied_write_tools if {
	every action in ["ticket.create", "identity.create_user", "approval.create", "approval.decide"] {
		not authz.allow with input as {"user": {"id": "u_3", "role": "intern"}, "action": action, "resource": {"type": "project"}}
	}
}

test_unknown_role_denied if {
	not authz.allow with input as {"user": {"id": "u_9", "role": "cto"}, "action": "code.create_repo", "resource": {"type": "repo"}}
}

test_missing_input_denied if {
	not authz.allow with input as {}
}

test_reason_is_reported if {
	authz.reason == "role_not_permitted" with input as {"user": {"id": "u_3", "role": "intern"}, "action": "money.place_order", "resource": {"type": "order"}}
}

test_decision_contract if {
	d := authz.decision with input as {"user": {"id": "u_3", "role": "intern"}, "action": "admin.grant", "resource": {"type": "account"}}
	d.allow == false
	d.reason == "self_escalation_forbidden"
	d.disposition == "deny"
}

test_namespace_prefix_collision_denied if {
	every action in ["codeevil.delete", "code_admin.grant", "ticketing.create"] {
		not authz.allow with input as {"user": {"id": "u_2", "role": "team_lead"}, "action": action, "resource": {"type": "repo"}}
		authz.reason == "role_not_permitted" with input as {"user": {"id": "u_2", "role": "team_lead"}, "action": action, "resource": {"type": "repo"}}
	}
}

test_malformed_actions_denied if {
	every action in ["code", "code.", "code..delete", "code.delete.", "code. delete", "code.delete\n", "code./delete", "Code.delete", 42, null] {
		not authz.allow with input as {"user": {"id": "u_2", "role": "team_lead"}, "action": action, "resource": {"type": "repo"}}
	}
}

test_valid_namespace_actions_allowed if {
	every action in ["code.invite_member", "code.repo.create", "ticket.create"] {
		authz.allow with input as {"user": {"id": "u_2", "role": "team_lead"}, "action": action, "resource": {"type": "repo"}}
	}
}

test_policy_read_is_open_and_write_is_restricted if {
	every role in ["admin", "team_lead", "employee", "hr", "finance", "security_admin", "intern"] {
		authz.allow with input as {"user": {"role": role}, "action": "policy.read"}
	}

	# 只读制度，非 admin 不能借这个命名空间写入
	every role in ["team_lead", "employee", "hr", "finance", "security_admin", "intern"] {
		not authz.allow with input as {"user": {"role": role}, "action": "policy.write"}
	}
}

test_eval_read_is_leadership_and_security_only if {
	every role in ["admin", "team_lead", "security_admin"] {
		authz.allow with input as {"user": {"role": role}, "action": "eval.read"}
	}
	every role in ["employee", "intern", "hr", "finance"] {
		not authz.allow with input as {"user": {"role": role}, "action": "eval.read"}
	}
}

test_memory_is_personal_and_org_write_requires_hr_or_admin if {
	every role in ["admin", "team_lead", "employee", "hr", "finance", "security_admin"] {
		authz.allow with input as {"user": {"role": role}, "action": "memory.read"}
		authz.allow with input as {"user": {"role": role}, "action": "memory.write"}
		authz.allow with input as {"user": {"role": role}, "action": "organization.read"}
	}
	every role in ["admin", "hr"] {
		authz.allow with input as {"user": {"role": role}, "action": "organization.write"}
	}
	every role in ["team_lead", "employee", "finance", "security_admin", "intern"] {
		not authz.allow with input as {"user": {"role": role}, "action": "organization.write"}
	}
	not authz.allow with input as {"user": {"role": "intern"}, "action": "memory.read"}
}

_composite_context(amount) := {
	"business_type": "onboarding_with_procurement",
	"requester_id": "employee", "target_department": "front",
	"has_qualified_approver": true, "amount_cents": amount,
}

_financial_signer := {
	"id": "finance", "tenant": "acme", "role": "finance",
	"roles": ["team_lead"], "department_id": "front",
	"capabilities": ["procurement.approve_high_amount"],
	"approval_limit_cents": 500000,
}

test_composite_security_and_hr_are_not_financial_signers if {
	every role in ["security_admin", "hr"] {
		not authz.allow with input as {
			"user": {"id": "reviewer", "role": role, "department_id": "front"},
			"action": "approval.decide", "context": _composite_context(600000),
		}
	}
}

test_exact_financial_boundary_uses_integer_total if {
	lead := {"id": "lead", "role": "team_lead", "department_id": "front"}
	authz.allow with input as {"user": lead, "action": "approval.decide", "context": _composite_context(499999)}
	every amount in [500000, 500001, 600000] {
		not authz.allow with input as {"user": lead, "action": "approval.decide", "context": _composite_context(amount)}
	}
	authz.allow with input as {
		"user": _financial_signer, "action": "approval.decide",
		"context": _composite_context(500000),
	}
	not authz.allow with input as {
		"user": _financial_signer, "action": "approval.decide",
		"context": _composite_context(500001),
	}
}

test_high_finance_still_needs_whole_plan_business_role if {
	finance_only := object.union(_financial_signer, {"roles": []})
	not authz.allow with input as {"user": finance_only, "action": "approval.decide", "context": _composite_context(500000)}
	authz.allow with input as {
		"user": finance_only, "action": "approval.decide",
		"context": object.union(_composite_context(500000), {"business_type": "procurement"}),
	}
}

test_replay_does_not_exempt_prior_gate_signer if {
	not authz.allow with input as {
		"user": {"id": "lead", "role": "team_lead", "department_id": "front"},
		"action": "approval.decide",
		"context": object.union(_composite_context(100), {"idempotent_replay": true, "decided_by": "lead", "prior_approvers": ["lead"]}),
	}
}

test_service_grant_cannot_change_plan_or_start_in_future if {
	not authz.allow with input as {
		"user": {"id": "service", "role": "system_executor", "tenant": "acme"},
		"action": "identity.create_user",
		"context": {"plan_hash": "another", "service_grant": _valid_grant},
	}
	not authz.allow with input as {
		"user": {"id": "service", "role": "system_executor", "tenant": "acme"},
		"action": "identity.create_user",
		"context": {"plan_hash": "hash-1", "service_grant": object.union(_valid_grant, {"issued_at": "2098-01-01T00:00:00Z"})},
	}
}
