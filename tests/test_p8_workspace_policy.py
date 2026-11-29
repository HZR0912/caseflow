"""P8 workspace capabilities: real OPA evaluation, no task DB required.

The endpoint itself is exercised elsewhere; here we pin the policy shape the
workspace view relies on: duties are granted by role + scoped context, and the
workspace must build the same context as the real route (self-target for
personnel reads, department scope for inventory, finance capability for ledger).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.test_authorization_closure import opa_decision

ROOT = Path(__file__).resolve().parents[1]


def user(role: str, **extra) -> dict:
    return {
        "id": "u-" + role,
        "role": role,
        "tenant": "t",
        "roles": [role],
        "department_id": "front",
        **extra,
    }


def scoped_context(own: str = "u", system: str = "identity") -> dict:
    """与 apps/api/workspace.py 中的 inventory 探针一致：目标与请求人都是本人。"""
    return {
        "requester_id": own,
        "target_id": own,
        "target_department": "front",
        "managed_departments": ["front"],
        "inventory_system": system,
    }


IDENTITIES = {
    "employee": {
        "approval.decide": False,
        "approval.execute": False,
        "money.read_ledger": False,
        "personnel.hr_confirm": False,
        "personnel.read": True,
        "inventory.read": True,
    },
    "team_lead": {
        "approval.decide": True,
        "approval.execute": True,
        "money.read_ledger": False,
        "personnel.handover_review": True,
        "inventory.read": True,
    },
    "hr": {
        "approval.decide": True,
        "personnel.hr_confirm": True,
        "money.read_ledger": False,
    },
    "finance": {
        "money.read_ledger": False,  # 无 inventory.finance 能力时仍拒绝
        "finance.policy.manage": False,
        "approval.execute": False,
    },
    "security_admin": {
        "approval.reconcile": True,
        "approval.resolve": True,
        "recovery.authorize": True,
    },
    "intern": {
        "approval.decide": False,
        "approval.execute": False,
    },
}


@pytest.mark.parametrize("role,expected", list(IDENTITIES.items()))
def test_workspace_probes_follow_the_real_policy(role, expected):
    for action, allowed in expected.items():
        # 探针的目标一律是本人：workspace 只判断"本人能否办理自己的事项"。
        payload = {
            "user": user(role),
            "action": action,
            "resource": {"type": "approval_request", "department_id": "front"},
            "context": (
                {"requester_id": "someone-else"}
                if action.startswith("approval.")
                else scoped_context("u-" + role)
            ),
        }
        decision = opa_decision(payload)
        assert decision["allow"] is allowed, (role, action, decision)


def test_finance_ledger_requires_the_capability_flag():
    payload = {
        "user": user("finance", capabilities=["inventory.finance"]),
        "action": "money.read_ledger",
        "resource": {"type": "approval_request"},
    }
    assert opa_decision(payload)["allow"] is True


def test_inventory_scope_rejects_out_of_department_targets():
    payload = {
        "user": user("team_lead"),
        "action": "inventory.read",
        "resource": {"type": "approval_request", "department_id": "back"},
        "context": {**scoped_context("other"), "target_department": "back"},
    }
    assert opa_decision(payload)["allow"] is False


def test_personnel_read_for_someone_else_needs_department_scope():
    own = {
        "user": user("employee"),
        "action": "personnel.read",
        "resource": {"type": "approval_request"},
        "context": {"target_id": "u-employee"},
    }
    other = {
        "user": user("intern"),
        "action": "personnel.read",
        "resource": {"type": "approval_request"},
        "context": {"target_id": "someone-else"},
    }
    assert opa_decision(own)["allow"] is True
    assert opa_decision(other)["allow"] is False


def test_unknown_action_and_inactive_subject_fail_closed():
    unknown = opa_decision(
        {
            "user": user("admin"),
            "action": "workspace.magic",
            "resource": {"type": "approval_request"},
        }
    )
    inactive = opa_decision(
        {
            "user": {**user("admin"), "active": False},
            "action": "approval.create",
            "resource": {"type": "approval_request"},
        }
    )
    assert unknown["allow"] is False
    assert inactive["allow"] is False
    assert inactive["reason"] == "subject_inactive"
