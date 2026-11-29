package caseflow.reconciliation_test

import data.caseflow.authz
import rego.v1

test_reconciliation_requires_admin_or_security_admin if {
	every action in ["approval.reconcile", "approval.resolve"] {
		every role in ["admin", "security_admin"] {
			authz.allow with input as {"user": {"role": role}, "action": action}
		}
		every role in ["team_lead", "employee", "intern", "hr", "finance"] {
			not authz.allow with input as {"user": {"role": role}, "action": action}
		}
	}
}
