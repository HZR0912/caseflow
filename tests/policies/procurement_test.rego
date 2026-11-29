package caseflow.authz

import rego.v1

# P7 procurement routing: the frozen amount and threshold decide the branch, and
# each gate needs a different role. These cases do not touch the supplier.

_base := {
	"action": "approval.decide",
	"resource": {"type": "approval_request", "id": "r1"},
	"context": {
		"business_type": "procurement",
		"requester_id": "emp",
		"requester_department": "front",
		"target_department": "front",
		"managed_departments": ["front"],
		"amount_cents": 120000,
		"threshold_cents": 500000,
		"currency": "CNY",
		"plan_hash": "p",
		"candidate_eligible": true,
		"has_qualified_approver": true,
	},
}

_lead := {"id": "lead", "role": "team_lead", "tenant": "t", "roles": ["team_lead"], "department_id": "front", "managed_departments": ["front"]}

_finance := {
	"id": "fin",
	"role": "finance",
	"tenant": "t",
	"roles": ["finance"],
	"department_id": "front",
	"managed_departments": ["front"],
	"capabilities": ["procurement.approve_high_amount"],
	"approval_limit_cents": 2000000,
}

_security := {"id": "sec", "role": "security_admin", "tenant": "t", "roles": ["security_admin"], "department_id": "front", "managed_departments": ["front"]}

_low_gate := object.union(_base, {
	"user": _lead,
	"context": object.union(_base.context, {
		"gate_id": "procurement",
		"required_capabilities": ["team_lead.approve"],
	}),
})

test_low_amount_lead_gate_allowed if {
	allow with input as _low_gate
}

test_high_amount_business_confirmation_needs_no_finance_role if {
	allow with input as object.union(_low_gate, {
		"context": object.union(_low_gate.context, {"amount_cents": 500001}),
	})
}

test_exact_threshold_business_confirmation_needs_no_finance_role if {
	allow with input as object.union(_low_gate, {
		"context": object.union(_low_gate.context, {"amount_cents": 500000}),
	})
}

test_threshold_800000_business_confirmation if {
	allow with input as object.union(_low_gate, {
		"context": object.union(_low_gate.context, {"amount_cents": 799999, "threshold_cents": 800000}),
	})
}

test_low_amount_rejects_finance_only_substitution if {
	# A finance-only approver has no team_lead role: the low gate must not accept it.
	not allow with input as object.union(_low_gate, {"user": _finance})
}

test_low_amount_rejects_security_substitution if {
	not allow with input as object.union(_low_gate, {"user": _security})
}

test_procurement_gate_rejects_out_of_department_lead if {
	not allow with input as object.union(_low_gate, {
		"user": object.union(_lead, {"department_id": "back", "managed_departments": ["back"]}),
		"context": object.union(_low_gate.context, {"managed_departments": ["back"]}),
	})
}

_high_gate := object.union(_base, {
	"user": _finance,
	"context": object.union(_base.context, {
		"gate_id": "finance",
		"required_capabilities": ["finance.approve"],
		"amount_cents": 500000,
	}),
})

test_high_amount_finance_gate_allowed if {
	allow with input as _high_gate
}

test_high_amount_rejects_plain_lead if {
	not allow with input as object.union(_high_gate, {"user": _lead})
}

test_high_amount_rejects_limit_below_amount if {
	not allow with input as object.union(_high_gate, {
		"user": object.union(_finance, {"approval_limit_cents": 499999}),
	})
}

test_high_amount_rejects_missing_capability if {
	not allow with input as object.union(_high_gate, {
		"user": object.union(_finance, {"capabilities": []}),
	})
}

test_procurement_self_approval_forbidden if {
	not allow with input as object.union(_low_gate, {
		"user": object.union(_lead, {"id": "emp"}),
		"context": object.union(_low_gate.context, {"requester_id": "emp", "candidate_eligible": true}),
	})
}

test_procurement_cross_gate_repeat_forbidden if {
	not allow with input as object.union(_high_gate, {
		"context": object.union(_high_gate.context, {"prior_approvers": ["fin"]}),
	})
}

test_procurement_gate_requires_eligible_candidate if {
	not allow with input as object.union(_low_gate, {
		"context": object.union(_low_gate.context, {"candidate_eligible": false}),
	})
}

# Threshold read/write: only finance with the management capability.
_finance_admin := object.union(_finance, {
	"capabilities": ["procurement.approve_high_amount", "finance.policy.manage", "inventory.finance"],
})

_threshold_write := {
	"user": _finance_admin,
	"action": "finance.policy.manage",
	"resource": {"type": "policy", "id": "procurement"},
	"context": {"target_department": "front", "managed_departments": ["front"]},
}

test_threshold_write_requires_management_capability if {
	not allow with input as object.union(_threshold_write, {
		"user": object.union(_finance_admin, {"capabilities": ["procurement.approve_high_amount"]}),
	})
}

test_threshold_write_requires_finance_role if {
	not allow with input as object.union(_threshold_write, {"user": _lead})
}

test_threshold_write_allowed_for_authorized_finance if {
	allow with input as _threshold_write
}

# Journal read is finance-scoped; a plain employee cannot read the company account.
_ledger_read := {
	"user": _finance_admin,
	"action": "money.read_ledger",
	"resource": {"type": "account", "id": "cny"},
	"context": {"target_department": "front", "managed_departments": ["front"]},
}

test_ledger_read_allowed_for_finance if {
	allow with input as _ledger_read
}

test_ledger_read_denied_for_employee if {
	# A fully explicit subject: object.union deep-merges, so a partial override
	# would keep the finance roles/capabilities and quietly test nothing.
	not allow with input as object.union(_ledger_read, {
		"user": {
			"id": "emp",
			"role": "employee",
			"tenant": "t",
			"department_id": "front",
			"roles": [],
			"capabilities": [],
			"managed_departments": [],
		},
	})
}

test_ledger_read_denied_without_inventory_capability if {
	not allow with input as object.union(_ledger_read, {
		"user": object.union(_finance_admin, {"capabilities": ["procurement.approve_high_amount"]}),
	})
}
