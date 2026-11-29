package caseflow.authz_test

import data.caseflow.authz
import rego.v1

test_employee_own_inventory if {
	authz.allow with input as {
		"user": {"id": "emp", "role": "employee"}, "action": "inventory.read",
		"resource": {"department_id": "front"},
		"context": {"requester_id": "emp", "target_id": "emp", "target_department": "front", "managed_departments": ["front"], "inventory_system": "identity"},
	}
}

test_inventory_finance_requires_explicit_capability if {
	not authz.allow with input as {
		"user": {"id": "finance", "role": "finance"}, "action": "inventory.finance",
		"resource": {"department_id": "front"},
		"context": {"requester_id": "finance", "target_id": "emp", "target_department": "front", "managed_departments": ["front"]},
	}
}

test_hr_cannot_read_money_inventory if {
	not authz.allow with input as {
		"user": {"id": "hr", "role": "hr"}, "action": "inventory.read",
		"resource": {"department_id": "front"},
		"context": {"requester_id": "hr", "target_id": "emp", "target_department": "front", "managed_departments": ["front"], "inventory_system": "money"},
	}
}

test_admin_cannot_manage_mapping_without_capability if {
	not authz.allow with input as {
		"user": {"id": "admin", "role": "admin"}, "action": "assets.manage",
		"resource": {"department_id": "front"},
		"context": {"requester_id": "admin", "target_id": "admin", "target_department": "front", "managed_departments": ["front"]},
	}
}
