package caseflow.authz

import rego.v1

lifecycle_input(gate, action) := object.union(asset_input, {
	"action": action,
	"context": object.union(asset_input.context, {"service_grant": object.union(asset_input.context.service_grant, {
		"gate_id": gate, "stage_id": gate,
		"allowed_operations": [action], "steps": {"s": {"operation": action}},
	})}),
})

test_lifecycle_finance_unbind_allowed if {
	allow with input as lifecycle_input("finance", "money.unbind_seat")
}

test_lifecycle_identity_disable_allowed if {
	allow with input as lifecycle_input("identity", "identity.soft_disable")
}

test_lifecycle_finance_cannot_disable_identity if {
	not allow with input as lifecycle_input("finance", "identity.soft_disable")
}

test_lifecycle_identity_cannot_grant_or_revoke_code if {
	not allow with input as lifecycle_input("identity", "code.revoke_member")
}

test_lifecycle_new_gates_still_require_resource_bindings if {
	not allow with input as lifecycle_input("finance", "money.unbind_seat")
		with input.context.service_grant.resource_bindings as {}
}
