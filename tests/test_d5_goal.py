"""Server date anchors and explicit changes, no network, model or database."""

from datetime import UTC, datetime

import pytest
from core.assistant.onboarding_options import goal
from core.assistant.protocol import Decision
from core.assistant.reasoning import project
from core.errors import ApprovalError


def test_relative_dates_use_shanghai_server_day():
    parsed = goal("明天到岗，权限到明年底", now=datetime(2026, 11, 6, 17, 30, tzinfo=UTC))
    assert parsed["server_date"] == "2026-11-07"
    assert parsed["proposed"] == {"start_date": "2026-11-08", "end_date": "2027-12-31"}


def test_resource_and_permission_changes_are_requests_not_authority():
    parsed = goal(
        "权限改为读写，岗位改为engineer，仓库改为研发", now=datetime(2026, 11, 6, tzinfo=UTC)
    )
    assert parsed["proposed"]["permission"] == "write"
    assert parsed["proposed"]["role"] == "engineer"
    assert parsed["proposed"]["resource_change"] == "研发"
    assert "repo_id" not in parsed["proposed"]


@pytest.mark.parametrize("minute,day", [(59, "2026-11-07"), (60, "2026-11-08")])
def test_shanghai_midnight_boundary(minute, day):
    now = datetime(2026, 11, 6, 15 if minute == 59 else 16, 59 if minute == 59 else 0, tzinfo=UTC)
    assert goal("明天到岗", now=now)["proposed"]["start_date"] == day


@pytest.mark.parametrize("field", ["purpose", "quantity"])
def test_model_cannot_claim_unsaved_user_facts(field):
    decision = Decision.model_validate(
        {
            "intent": "onboarding",
            "questions": ["confirm_business_fields"],
            "facts": [{"field": field, "source": "user", "source_field": field}],
        }
    )
    with pytest.raises(ApprovalError, match="assistant_fact_source_missing"):
        project(decision, "onboarding", {"facts": {}}, [])
