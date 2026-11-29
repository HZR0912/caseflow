"""Presentation boundaries: no plan mutation, false delivery, or onboarding default."""

from copy import deepcopy

import pytest
from core.graph.business_projection import project


@pytest.mark.parametrize(
    "snapshot,kind,allowed,forbidden",
    [
        (
            {
                "procurement": {
                    "total_cents": 16500,
                    "quotes": [{"item_id": "ci", "quantity": 3}],
                    "assignee_ids": ["emp"],
                }
            },
            "procurement",
            "商品与数量",
            "入职日期",
        ),
        (
            {"onboarding_p5": {"hr_records": [{"person_id": "emp"}]}},
            "onboarding",
            "入职日期",
            "商品与数量",
        ),
        ({"onboarding_p5": {}, "procurement": {"total_cents": 0}}, "procurement", "用途", "邮箱域"),
        (
            {
                "onboarding_p5": {"hr_records": [{"person_id": "emp"}]},
                "procurement": {"total_cents": 5500},
            },
            "onboarding_procurement",
            "入职日期",
            "退款用途",
        ),
        (
            {"lifecycle": {"mode": "offboarding", "subject_id": "emp"}},
            "offboarding",
            "办理对象",
            "入职日期",
        ),
        ({"lifecycle": {"mode": "role_change"}}, "role_change", "办理对象", "入职日期"),
        (
            {
                "lifecycle": {
                    "mode": "role_change",
                    "role_change_templates": {"temporary_access": True},
                }
            },
            "temporary_access",
            "办理对象",
            "入职日期",
        ),
        (
            {
                "procurement": {
                    "total_cents": 5500,
                    "refund": {"order_id": "o", "amount_cents": 5500},
                }
            },
            "refund",
            "原订单",
            "邮箱域",
        ),
        (
            {"business_type": "legacy-unknown", "facts": {"employees": [{"name": "old"}]}},
            "unknown",
            "业务类型",
            "入职日期",
        ),
        ({}, "unknown", "业务类型", "入职日期"),
    ],
)
def test_business_fields_and_current_gate_checklist(snapshot, kind, allowed, forbidden):
    record = dict(
        id="r",
        status="awaiting_approval",
        snapshot=snapshot,
        current_gate="finance",
        plan_hash="a" * 64,
    )
    before = deepcopy(record)
    value = project(record)
    assert value["business_type"] == kind
    labels = {f["label"] for f in value["fields"]}
    assert allowed in labels and forbidden not in labels
    if snapshot.get("lifecycle"):
        assert "原席位、使用人与本关解绑范围" in value["checklist"]
    else:
        assert "当前规则版本、额度及独立签署资格" in value["checklist"]
    assert record == before
    assert value["delivery"] is None  # Proposed assignees are never delivery evidence.


def test_zero_remaining_still_has_full_frozen_approval_and_no_implicit_payment():
    result = project(
        dict(
            status="awaiting_approval",
            snapshot={
                "procurement": {
                    "total_cents": 0,
                    "source_revision": {"paid_cents": 999800},
                    "approval_total_cents": 999800,
                }
            },
        )
    )
    assert result["financials"]["original_paid_cents"] == 999800
    assert result["financials"]["version_payable_cents"] == 0
    assert result["financials"]["approval_cents"] == 999800
    assert not result["approval"]["can_decide"]
    assert result["title"].startswith("补正")


def test_per_item_assignments_are_requests_and_never_delivery_evidence():
    value = project(
        dict(
            snapshot={
                "procurement": {
                    "total_cents": 5500,
                    "assignee_ids": [],
                    "assignments": {"ci-seat": [{"person_id": "emp"}]},
                }
            }
        )
    )
    assert next(f["value"] for f in value["fields"] if f["label"] == "申请使用人") == "emp"
    assert value["delivery"] is None


def test_refund_original_paid_uses_real_payment_evidence_or_stays_unknown():
    record = dict(
        snapshot={
            "procurement": {
                "total_cents": 5500,
                "refund": {"amount_cents": 5500, "order_id": "original"},
            }
        }
    )
    assert project(record)["financials"]["original_paid_cents"] is None
    payments = {"confirmed_paid_cents": 11000, "entries": [{"entry_type": "purchase"}]}
    result = project(record, payments=payments)
    assert result["financials"]["original_paid_cents"] == 11000
    assert result["financials"]["version_payable_cents"] == 0


@pytest.mark.parametrize(
    "gate,label",
    [
        ("finance", "席位解绑确认"),
        ("new_access", "目标部门新增权限确认"),
        ("foundation", "职责交接确认"),
        ("identity", "账号停用确认"),
    ],
)
def test_lifecycle_gate_does_not_inherit_purchase_payment_semantics(gate, label):
    value = project(
        dict(
            current_gate=gate,
            status="awaiting_approval",
            can_decide=True,
            snapshot={"lifecycle": {"mode": "role_change"}},
        )
    )
    assert label in value["approval"]["semantics"]
    assert "付款" not in value["approval"]["semantics"]
    if gate == "finance":
        assert "原席位、使用人与本关解绑范围" in value["checklist"]
        assert all("付款或退款口径" not in row for row in value["checklist"])
