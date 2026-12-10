"""Exercise the disposable demo directory through the authorized procurement API."""

import json
from hashlib import sha256
from secrets import token_urlsafe

import pytest
from apps.api.settings import AuthCredential
from core.assistant.procurement_goal import named_recipients
from scripts.procurement_chat_demo import activate_company_logins

from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


async def test_demo_directory_resolves_chinese_names_with_original_authority(procurement, tmp_path):
    from scripts.procurement_company_directory import prepare_company_directory

    expected = {
        "employee_01": ("林澈", "employee", "front"),
        "employee_02": ("周宁", "employee", "front"),
        "hr_01": ("许岚", "hr", "front"),
        "manager_01": ("陈衡", "team_lead", "front"),
        "employee_03": ("方言", "employee", "back"),
        "employee_04": ("沈禾", "employee", "back"),
        "hr_02": ("苏晴", "hr", "back"),
        "manager_02": ("顾远", "team_lead", "back"),
        "senior_manager_01": ("何峻", "team_lead", "company"),
        "finance_01": ("唐静", "finance", "company"),
    }
    c = procurement
    config = c["holder"][0]
    original = {item.user_id: item.model_copy(deep=True) for item in config.auth_credentials}
    subjects = c["subjects"].copy()
    credentials = await prepare_company_directory(c)
    assert all(isinstance(item, AuthCredential) for item in credentials)
    final = {item.user_id: item for item in credentials}
    assert len(final) == len(credentials)
    assert c["holder"][0] is config and c["api"].state.settings is config
    assert c["subjects"] == subjects
    if final.get("service") != original["service"] or any(
        original.get(item.user_id) != item for item in config.auth_credentials
    ):
        pytest.fail("An existing fixture credential changed", pytrace=False)

    # The caller owns token rotation and publication; keep test tokens in memory.
    tokens = {actor: token_urlsafe(24) for actor in expected}
    c["holder"][0] = config.model_copy(
        update={
            "auth_credentials": [
                item.model_copy(
                    update={"token_sha256": sha256(tokens[item.user_id].encode()).hexdigest()}
                )
                if item.user_id in tokens
                else item
                for item in credentials
            ]
        }
    )
    for actor, (_, role, department) in expected.items():
        headers = auth(tokens[actor])
        for _ in range(2):
            identity = await c["client"].get("/v1/approval-requests/identity", headers=headers)
            assert identity.status_code == 200, actor
            body = identity.json()
            assert (body["id"], body["role"], body["department_id"], body["active"]) == (
                actor,
                role,
                department,
                True,
            )
            assert set(body["roles"]) <= {role}
            if actor in {"senior_manager_01", "finance_01"}:
                assert set(body["managed_departments"]) == {"front", "back"}
            if actor == "finance_01":
                assert body["approval_limit_cents"] == 2_000_000
                assert set(body["capabilities"]) == {
                    "procurement.approve_high_amount",
                    "inventory.finance",
                    "finance.preview_balance",
                }
        allowed = {
            person: (name, dept)
            for person, (name, _, dept) in expected.items()
            if person == actor
            or actor == "senior_manager_01"
            or (role in {"hr", "team_lead"} and dept == department)
        }
        response = await c["client"].get("/v1/procurement/people", headers=headers)
        assert response.status_code == 200
        visible = response.json()
        assert visible["department_id"] == department
        assert {
            item["id"]: (item["display_name"], item["department_id"]) for item in visible["items"]
        } == allowed
        if actor != "senior_manager_01":
            for person, (name, _, _) in expected.items():
                permitted = person in allowed
                assert named_recipients(f"分配给{name}", visible) == ([person] if permitted else [])

    assert final.keys() == expected.keys() | {"service"}
    for actor in ("emp", "security"):
        old = await c["client"].get("/v1/approval-requests/identity", headers=auth(actor))
        assert old.status_code == 401
    for actor in ("manager_01", "manager_02"):
        context = await c["client"].get(
            "/v1/memory/organization/context", headers=auth(tokens[actor])
        )
        assert context.status_code == 200
        assert context.json()["manager_chain"] == ["senior_manager_01"]
    finance = await c["client"].get("/v1/procurement/account", headers=auth(tokens["finance_01"]))
    assert finance.status_code == 200

    for actor, roles in (
        (
            "hr_01",
            {
                "employee_01": "engineer",
                "employee_02": "engineer",
                "hr_01": "hr",
                "manager_01": "team_lead",
            },
        ),
        (
            "hr_02",
            {
                "employee_03": "engineer",
                "employee_04": "engineer",
                "hr_02": "hr",
                "manager_02": "team_lead",
            },
        ),
    ):
        personnel = await c["client"].get("/v1/onboarding/personnel", headers=auth(tokens[actor]))
        assert personnel.status_code == 200
        assert {row["person_id"]: row["job_role"] for row in personnel.json()["items"]} == roles

    # Registration still rejects employees and HR outside their own department.
    for actor, target in (
        ("employee_01", "employee_02"),
        ("hr_01", "employee_03"),
        ("hr_02", "employee_01"),
    ):
        denied = await c["client"].put(
            "/v1/onboarding/personnel",
            headers=auth(tokens[actor]),
            json={
                "person_id": target,
                "display_name": "禁止改名",
                "username": target,
                "job_role": "engineer",
                "employment_start": "2026-01-01",
                "employment_end": "2026-12-31",
                "expected_version": 1,
            },
        )
        assert denied.status_code == 403

    candidate = tmp_path / ("b" * 32)
    candidate.mkdir()
    (candidate / "api.port").write_text("62112", encoding="ascii")
    url = "http://127.0.0.1:62112"
    await activate_company_logins(c["client"], candidate, url, tokens, "disabled")
    ready = json.loads((candidate / "ready.json").read_text(encoding="utf-8"))
    assert set(ready) == {"status", "url", "model"}
    assert ready["status"] == "ready" and ready["url"] == url + "/approvals#/assistant"
    sheet = (tmp_path / "company-logins.md").read_text(encoding="utf-8")
    if any(code not in sheet for code in tokens.values()):
        pytest.fail("a verified code is missing from the private sheet", pytrace=False)
