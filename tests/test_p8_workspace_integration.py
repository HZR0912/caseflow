"""P8 workspace capability endpoint over real HTTP/OPA/PostgreSQL.

Uses the existing isolated `closed` fixture (synthetic identities and organization,
real OPA, real PostgreSQL). The endpoint is read-only; assertions pin that it
reflects policy, not frontend role strings.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from apps.api.workspace import WorkspaceCapabilities

from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401

pytestmark = pytest.mark.integration


def test_browser_capability_schema_is_generated_from_actual_response_model():
    schema = Path(__file__).resolve().parents[1] / "apps/web/src/workspace-capabilities.schema.json"
    assert (
        json.loads(schema.read_text(encoding="utf-8")) == WorkspaceCapabilities.model_json_schema()
    )


@pytest.mark.parametrize(
    "text,business",
    [
        ("我要转岗到后端研发岗位", "role_change"),
        ("本人申请转岗，请两侧部门核对职责交接与新增权限", "role_change"),
        ("申请离职交接", "offboarding"),
        ("采购一个软件席位用于研发", "procurement"),
    ],
)
async def test_narrative_routes_to_typed_confirmation_without_authorizing_effects(
    closed,  # noqa: F811
    text,
    business,
):
    c = closed
    before = c["store"].snapshot(c["tenant"])
    result = await c["client"].post("/v1/plans/preview", headers=auth("emp"), json={"text": text})
    assert result.status_code == 200, result.text
    value = result.json()
    assert value["business_type"] == business and not value["submitted"]
    assert value["confirmation_required"]
    assert text in value["draft"].values()
    assert "plan" not in value
    assert c["store"].snapshot(c["tenant"]) == before


async def test_conflicting_departure_and_transfer_requires_explicit_business_confirmation(
    closed,  # noqa: F811
):
    c = closed
    before = c["store"].snapshot(c["tenant"])
    response = await c["client"].post(
        "/v1/plans/preview", headers=auth("emp"), json={"text": "请同时办理我的离职和转岗"}
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "personnel_business_type_conflict"
    assert c["store"].snapshot(c["tenant"]) == before


CASES = [
    (
        "emp",
        ["can_request_procurement"],
        ["can_review_requests", "can_execute", "can_read_ledger"],
    ),
    (
        "lead",
        ["can_review_requests", "can_execute"],
        ["can_read_ledger", "can_manage_threshold"],
    ),
    (
        "hr",
        ["can_review_requests", "can_confirm_personnel"],
        ["can_read_ledger", "can_execute"],
    ),
    (
        "security",
        ["can_reconcile", "can_resolve", "can_authorize_recovery"],
        ["can_confirm_personnel"],
    ),
    ("intern", [], ["can_request_procurement", "can_review_requests"]),
]


@pytest.mark.parametrize("who,yes,no", CASES)
async def test_capabilities_follow_policy_not_role_strings(
    closed,  # noqa: F811
    who,
    yes,
    no,
):
    response = await closed["client"].get("/v1/workspace/capabilities", headers=auth(who))
    assert response.status_code == 200, response.text
    body = response.json()
    # Match the actual endpoint model rather than a hand-written frontend-only field.
    assert set(body) == set(WorkspaceCapabilities.model_fields)
    assert WorkspaceCapabilities.model_validate(body).model_dump() == body
    assert "can_read_inventory" not in body
    assert body["tenant"] == closed["tenant"]
    assert body["member_active"] is True
    assert body["roles"]
    for name in yes:
        assert body[name] is True, (who, name, body)
    for name in no:
        assert body[name] is False, (who, name, body)


async def test_capabilities_are_fail_closed_without_credentials(closed):  # noqa: F811
    response = await closed["client"].get("/v1/workspace/capabilities")
    assert response.status_code == 401


async def test_capabilities_do_not_grant_ledger_without_finance_capability(
    closed,  # noqa: F811
):
    plain = await closed["client"].get("/v1/workspace/capabilities", headers=auth("plain_finance"))
    finance = await closed["client"].get("/v1/workspace/capabilities", headers=auth("finance"))
    # `closed.finance` 有高额审批能力，但没有 inventory.finance 资金读取能力。
    assert plain.json()["can_read_ledger"] is False
    assert finance.json()["can_read_ledger"] is False
    assert finance.json()["can_review_requests"] is True
