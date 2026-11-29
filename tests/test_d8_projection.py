"""Pure follow-up classification; no paid calls or synthetic business success."""

import pytest
from core.assistant.followup import progress


@pytest.mark.parametrize(
    "record,business,closed,state",
    [
        (
            {"status": "blocked", "execution": {"steps": [{"outcome_unknown": True}]}},
            {},
            False,
            "unknown",
        ),
        ({"status": "blocked"}, {}, True, "manually_closed"),
        (
            {"status": "blocked", "execution": {"status": "compensation_waiting"}},
            {},
            False,
            "compensating",
        ),
        ({"status": "blocked"}, {"delivery": {"status": "partially_delivered"}}, False, "partial"),
        (
            {"status": "blocked"},
            {"delivery": {"status": "purchased_unassigned"}},
            False,
            "unassigned",
        ),
        ({"status": "awaiting_approval"}, {}, False, "waiting_others"),
        (
            {"status": "queued", "waiting_reason": "onboarding_effective_at_pending"},
            {},
            False,
            "waiting_effective",
        ),
        ({"status": "running"}, {}, False, "running"),
        (
            {"status": "cancelled"},
            {"delivery": {"status": "partially_delivered"}},
            False,
            "cancelled",
        ),
        ({"status": "succeeded"}, {}, False, "succeeded"),
        ({"status": "awaiting_approval", "expired": True}, {}, False, "expired"),
        ({"status": "succeeded", "expired": True}, {}, False, "succeeded"),
        (
            {
                "status": "executing",
                "approval_view": {
                    "status": "blocked",
                    "execution": {"steps": [{"outcome_unknown": True}]},
                },
            },
            {},
            False,
            "unknown",
        ),
    ],
)
def test_followup_keeps_approval_payment_delivery_and_closure_distinct(
    record, business, closed, state
):
    assert progress(record, business, closed)[0] == state
