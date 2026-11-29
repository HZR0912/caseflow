"""Project a P5 recipient only from the signed target and a confirmed account result."""

from copy import deepcopy

import pytest
from core.procurement.delivery import delivery_person


@pytest.mark.parametrize("change", [None, "unknown", "failed", "wrong_target", "other_step"])
def test_onboarding_seat_recipient_requires_proven_account_and_exact_target(change):
    snapshot = {
        "plan": {
            "steps": [
                {"id": "p1_user", "operation": "identity.create_user"},
                {"id": "bind_1_1", "arguments": {"user_id": {"step": "p1_user", "field": "id"}}},
            ]
        },
        "onboarding_p5": {"hr_records": [{"person_id": "emp"}]},
    }
    context = {"assignee_ids": ["emp"]}
    entries = [
        {
            "step_id": "p1_user",
            "operation": "identity.create_user",
            "status": "succeeded",
            "result": {"id": "receipt-account"},
        }
    ]
    original = deepcopy(snapshot)
    if change == "unknown":
        entries[0]["outcome_unknown"] = True
    elif change == "failed":
        entries[0]["status"] = "retry_waiting"
    elif change == "wrong_target":
        context["assignee_ids"] = ["other"]
    elif change == "other_step":
        snapshot["plan"]["steps"][0]["operation"] = "ticket.create_ticket"
        original = deepcopy(snapshot)
    assert delivery_person(snapshot, context, entries, "bind_1_1") == (
        "emp" if change is None else None
    )
    assert snapshot == original


def test_existing_procurement_assignment_still_resolves_without_onboarding():
    snapshot = {"plan": {"steps": [{"id": "bind", "arguments": {"user_id": "known-account"}}]}}
    context = {
        "assignments": {"item": [{"person_id": "peer", "identity_user_id": "known-account"}]}
    }
    assert delivery_person(snapshot, context, [], "bind") == "peer"
