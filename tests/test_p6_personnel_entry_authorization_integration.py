"""Actual scoped personnel intake and current-directory read authorization."""

from datetime import UTC, datetime

import pytest

from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p6_personnel_integration import intake

pytestmark = pytest.mark.integration
__all__ = ["closed", "opa_server"]


@pytest.mark.parametrize("actor", ["lead", "hr"])
async def test_scoped_delegate_is_requester_without_replacing_target_person(closed, actor):
    c = closed
    before = c["store"].snapshot(c["tenant"])
    row = await intake(c, actor=actor)
    assert row["requester"] == actor and row["target_person_id"] == "emp"
    assert row["department_id"] == "front" and row["status"] == "waiting_hr"
    assert not row["execution"]
    denied = await c["client"].get("/v1/personnel/requests/" + row["id"], headers=auth("other"))
    assert denied.status_code == 403, denied.text
    listing = await c["client"].get("/v1/personnel/requests", headers=auth("other"))
    assert listing.status_code == 200 and row["id"] not in {
        i["id"] for i in listing.json()["items"]
    }
    async with c["service"].connection() as conn:
        saved = await (
            await conn.execute(
                "SELECT requester,person_id FROM personnel_requests WHERE id=%s", (row["id"],)
            )
        ).fetchone()
        events = await (
            await conn.execute(
                "SELECT actor FROM personnel_events WHERE request_id=%s", (row["id"],)
            )
        ).fetchall()
    assert saved == {"requester": actor, "person_id": "emp"} and events == [{"actor": actor}]
    assert c["store"].snapshot(c["tenant"]) == before


async def test_employee_cannot_confirm_personnel_or_authorize_own_handover(closed):
    c = closed
    row = await intake(c)
    before = c["store"].snapshot(c["tenant"])
    root = "/v1/personnel/requests/" + row["id"]
    for actor in ("emp", "lead"):
        response = await c["client"].post(
            root + "/hr-confirmation",
            headers=auth(actor),
            json=dict(
                expected_version=row["version"],
                effective_at=datetime.now(UTC).isoformat(),
                employment_status="confirmed_departing",
            ),
        )
        assert response.status_code == 403, response.text
    for suffix, method, body in (
        ("/recipients", "PUT", dict(recipients=[])),
        (
            "/handover-review",
            "POST",
            dict(
                reason="Cannot self approve",
                failure_policy="manual_receipt_bound_restore_preserve_common",
            ),
        ),
    ):
        response = await c["client"].request(
            method,
            root + suffix,
            headers=auth("emp"),
            json=dict(expected_version=row["version"], **body),
        )
        assert response.status_code == 403, response.text
    response = await c["client"].get(root, headers=auth("emp"))
    assert response.status_code == 200 and response.json()["status"] == "waiting_hr"
    assert len(response.json()["events"]) == 1 and not response.json()["execution"]
    assert c["store"].snapshot(c["tenant"]) == before


async def test_directory_disable_revokes_all_new_personnel_read_surfaces(closed):
    c = closed
    row = await intake(c)
    before = c["store"].snapshot(c["tenant"])
    response = await c["client"].get("/v1/memory/organization", headers=auth("admin"))
    assert response.status_code == 200, response.text
    directory = response.json()
    response = await c["client"].put(
        "/v1/memory/organization",
        headers=auth("admin"),
        json=dict(
            expected_version=directory["version"],
            departments=directory["departments"],
            systems=directory["systems"],
            members=[
                {**m, "active": False} if m["id"] == "emp" else m for m in directory["members"]
            ],
        ),
    )
    assert response.status_code == 200, response.text
    for path in (
        "/v1/personnel/requests",
        "/v1/personnel/requests/" + row["id"],
        "/v1/personnel/temporary-grants",
    ):
        response = await c["client"].get(path, headers=auth("emp"))
        assert response.status_code == 403, (path, response.text)
    response = await c["client"].get("/v1/personnel/requests/" + row["id"], headers=auth("hr"))
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "waiting_hr" and not response.json()["execution"]
    assert c["store"].snapshot(c["tenant"]) == before


async def test_other_department_hr_actions_use_authorized_scope_then_revoke(closed):
    c = closed
    row = await intake(c)
    before = c["store"].snapshot(c["tenant"])
    directory = (await c["client"].get("/v1/memory/organization", headers=auth("admin"))).json()
    changed = await c["client"].put(
        "/v1/memory/organization",
        headers=auth("admin"),
        json=dict(
            expected_version=directory["version"],
            departments=directory["departments"],
            systems=directory["systems"],
            members=[
                {**m, "department_id": "back"} if m["id"] == "hr" else m
                for m in directory["members"]
            ],
        ),
    )
    assert changed.status_code == 200, changed.text
    credentials = [
        item.model_copy(update={"department_id": "back", "managed_departments": ["front"]})
        if item.user_id == "hr"
        else item
        for item in c["holder"][0].auth_credentials
    ]
    c["holder"][0] = c["holder"][0].model_copy(update={"auth_credentials": credentials})
    path = "/v1/personnel/requests/" + row["id"]
    readable = await c["client"].get(path, headers=auth("hr"))
    assert readable.status_code == 200, readable.text
    action = readable.json()["actions"]["hr_confirm"]
    assert action["allowed"] and action["scope"] == {"person_id": "emp", "department_id": "front"}
    assert "hr" in readable.json()["followup"]["candidate_ids"]
    capabilities = await c["client"].get("/v1/workspace/capabilities", headers=auth("hr"))
    assert capabilities.status_code == 200 and capabilities.json()["can_confirm_personnel"]
    assert "front" in capabilities.json()["managed_departments"]
    c["holder"][0] = c["holder"][0].model_copy(
        update={
            "auth_credentials": [
                item.model_copy(update={"managed_departments": ["back"]})
                if item.user_id == "hr"
                else item
                for item in credentials
            ]
        }
    )
    denied = await c["client"].get(path, headers=auth("hr"))
    assert denied.status_code == 403, denied.text
    own = await c["client"].get(path, headers=auth("emp"))
    assert own.status_code == 200, own.text
    assert "hr" not in own.json()["followup"]["candidate_ids"]
    assert own.json()["next_responsible_person"] != "hr"
    write = await c["client"].post(
        path + "/hr-confirmation",
        headers=auth("hr"),
        json={
            "expected_version": row["version"],
            "effective_at": datetime.now(UTC).isoformat(),
            "employment_status": "confirmed_departing",
        },
    )
    assert write.status_code == 403, write.text
    assert c["store"].snapshot(c["tenant"]) == before
