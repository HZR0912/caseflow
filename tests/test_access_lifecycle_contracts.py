"""Closed inputs reject scope ambiguity before any supplier operation is possible."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from core.access_lifecycle.contracts import CaseWrite, LifecycleRequest
from pydantic import ValidationError


def valid_request():
    return dict(
        case_id=str(uuid4()),
        version=1,
        mode="offboarding",
        subject_id="person",
        scope=dict(department_id="dept"),
        effective_at=datetime.now(UTC),
        snapshot_id=str(uuid4()),
    )


@pytest.mark.parametrize(
    "patch",
    [
        {"version": "1"},
        {"version": True},
        {"snapshot_id": "-" * 36},
        {"mode": "disable_everything"},
        {"scope": {"department_id": "dept", "admin": True}},
        {"effective_at": datetime(2026, 10, 29)},
        {"trusted": True},
        {
            "recipient_mapping": [dict(system="code", resource_id="repository:r", account_id="a")]
            * 2
        },
    ],
)
def test_ambiguous_or_extra_input_is_rejected(patch):
    with pytest.raises(ValidationError):
        LifecycleRequest.model_validate({**valid_request(), **patch})


@pytest.mark.parametrize("mode", ["expiry", "role_change", "onboarding_rollback"])
def test_differential_modes_cannot_request_implicit_full_scope(mode):
    with pytest.raises(ValidationError, match="differential_scope_required"):
        CaseWrite(
            mode=mode,
            subject_id="person",
            scope=dict(department_id="dept"),
            effective_at=datetime.now(UTC),
        )


def test_offboarding_cannot_hide_retained_entitlements():
    with pytest.raises(ValidationError, match="offboarding_requires_exhaustive_scope"):
        CaseWrite(
            mode="offboarding",
            subject_id="person",
            effective_at=datetime.now(UTC),
            scope=dict(
                department_id="dept", retain=[dict(system="code", resource_id="membership:m")]
            ),
        )
