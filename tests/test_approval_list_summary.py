"""The work queue receives useful labels without copying employee details."""

from core.graph.approval_service import ApprovalService


def test_list_summary_uses_frozen_facts_without_personal_details():
    snapshot = {
        "facts": {
            "role": "前端开发",
            "employees": [{"name": "<name:1>", "username": "<username:1>"}],
            "repo_id": "repo_team",
            "project_id": "project_onboarding",
            "email_domain": "example.com",
        },
        "plan": {"steps": [{"arguments": {"user_id": "private"}}]},
    }
    assert ApprovalService.list_summary(snapshot) == {
        "role": "前端开发",
        "employee_count": 1,
        "repo_id": "repo_team",
        "project_id": "project_onboarding",
    }


def test_list_summary_handles_legacy_incomplete_snapshots():
    assert ApprovalService.list_summary({}) == {
        "role": None,
        "employee_count": 0,
        "repo_id": None,
        "project_id": None,
    }
