package caseflow.authz

import rego.v1

asset_input := {
	"user": {"id": "svc", "role": "system_executor", "tenant": "t", "active": true},
	"action": "code.revoke_member",
	"context": {"plan_hash": "p", "service_grant": {
		"tenant": "t", "request_id": "r", "plan_hash": "p",
		"allowed_operations": ["code.revoke_member"],
		"issued_at": "2026-01-01T00:00:00Z", "expires_at": "2099-01-01T00:00:00Z",
		"plan_version": 2, "gate_id": "access", "stage_id": "access", "contract_digest": "d",
		"steps": {"s": {"operation": "code.revoke_member"}},
		"resource_bindings": {"s": {"resource_id": "membership:m", "expected_version": "v", "snapshot_id": "i"}},
	}},
}

test_asset_stage_bound_service_allowed if {
	allow with input as asset_input
}

test_asset_legacy_grant_denied if {
	grant := object.union(asset_input.context.service_grant, {"plan_version": 1})
	ctx := object.union(asset_input.context, {"service_grant": grant})
	not allow with input as object.union(asset_input, {"context": ctx})
}

test_asset_future_gate_denied if {
	grant := object.union(asset_input.context.service_grant, {"gate_id": "foundation", "stage_id": "foundation"})
	ctx := object.union(asset_input.context, {"service_grant": grant})
	not allow with input as object.union(asset_input, {"context": ctx})
}

test_asset_resource_binding_required if {
	not allow with input as asset_input with input.context.service_grant.resource_bindings as {}
}

role_grant_input := object.union(asset_input, {
	"action": "code.grant_member",
	"context": object.union(asset_input.context, {"service_grant": object.union(asset_input.context.service_grant, {
		"allowed_operations": ["code.grant_member"],
		"gate_id": "new_access", "stage_id": "new_access",
		"steps": {"s": {"operation": "code.grant_member"}},
	})}),
})

test_role_new_member_requires_its_separate_gate if {
	allow with input as role_grant_input
	not allow with input as role_grant_input with input.context.service_grant.gate_id as "access" with input.context.service_grant.stage_id as "access"
	not allow with input as role_grant_input with input.context.service_grant.resource_bindings as {}
}

test_legacy_seat_compensation_keeps_receipt_bound_permission if {
	legacy := {
		"user": {"id": "svc", "role": "system_executor", "tenant": "t"},
		"action": "money.unbind_seat",
		"context": {
			"plan_hash": "p", "compensation_source_step_id": "bind", "compensation_source_key": "cf7:original",
			"service_grant": {
				"tenant": "t", "request_id": "r", "plan_hash": "p",
				"allowed_operations": ["money.bind_seat", "money.unbind_seat"],
				"issued_at": "2026-01-01T00:00:00Z", "expires_at": "2099-01-01T00:00:00Z",
				"steps": {"bind": {"operation": "money.bind_seat"}},
			},
		},
	}
	allow with input as legacy
	not allow with input as legacy with input.context.compensation_source_step_id as "another"
	not allow with input as legacy with input.context.compensation_source_key as ""
}
