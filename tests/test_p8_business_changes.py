"""Business values never expose arbitrary preview fields or claim execution."""

import json

from core.graph.business_changes import preview_changes


def test_preview_permission_and_account_values_exclude_sensitive_fields():
    result = preview_changes(
        {
            "preview": {
                "steps": [
                    {
                        "step_id": "access",
                        "status": "ok",
                        "diff": [
                            {
                                "collection": "members",
                                "before": {"permission": "read", "token": "secret"},
                                "after": {"permission": "write", "email": "private@example.com"},
                            },
                            {
                                "collection": "users",
                                "before": {"active": True},
                                "after": {"active": False},
                            },
                            {"collection": "sessions", "after": {"token": "secret"}},
                        ],
                    }
                ]
            }
        }
    )
    assert [(r["before"], r["after"]) for r in result] == [("只读", "读写"), ("有效", "已停用")]
    assert all(r["basis"] == "preview" for r in result)
    assert "secret" not in json.dumps(result) and "private@example.com" not in json.dumps(result)


def test_preview_amount_is_exact_and_untrusted_values_do_not_escape():
    result = preview_changes(
        {
            "preview": {
                "steps": [
                    {
                        "step_id": "order",
                        "status": "conflict",
                        "diff": [
                            {
                                "collection": "orders",
                                "before": None,
                                "after": {"quantity": 1, "total_cents": 500001, "currency": "CNY"},
                            },
                            {
                                "collection": "members",
                                "before": None,
                                "after": {"permission": {"token": "secret"}},
                            },
                        ],
                    }
                ]
            }
        }
    )
    assert next(r for r in result if r["field"] == "total_cents")["after"] == "¥5000.01（CNY）"
    assert all(r["status"] == "conflict" for r in result)
    assert result[-1]["after"] == "未提供，无法核验"
    assert preview_changes({}) == []
