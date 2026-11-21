"""Stopped P5 effects enter the existing independently approved P4 rollback.

All writes and reads below use real PostgreSQL, OPA, API and the MockCorp MCP
subprocess. Synthetic unrelated resources are initialized through the isolated
supplier domain service; no business state is fabricated by SQL.
"""

from uuid import uuid4

import pytest
from apps.api.auth import subject_from_credential
from apps.mockcorp.models import MockSettings
from apps.mockcorp.service import MockCorp

from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p5_onboarding_integration import decide, p5_body, submit

pytestmark = pytest.mark.integration
__all__ = ["closed", "opa_server"]


def enable_rollback_authority(c):
    """A separate current security/manager authority, never an admin stand-in."""
    c["holder"][0] = c["holder"][0].model_copy(
        update={
            "mockcorp_transport": "mcp_stdio",
            "auth_credentials": [
                value.model_copy(
                    update={
                        "roles": [*value.roles, "team_lead"],
                        "capabilities": [*value.capabilities, "assets.manage"],
                    }
                )
                if value.user_id == "security"
                else value.model_copy(update={"roles": [*value.roles, "security_admin"]})
                if value.user_id == "hr"
                else value
                for value in c["holder"][0].auth_credentials
            ],
        }
    )
    credential = next(v for v in c["holder"][0].auth_credentials if v.user_id == "security")
    return subject_from_credential(credential)


async def failed_onboarding(c):
    body, _ = await p5_body(c)
    row = await submit(c, body)
    approved = await decide(c, row, "lead", "foundation")
    assert approved.status_code == 200, approved.text
    # An unrelated external allocation races the read-only preview. The actual
    # supplier email uniqueness invariant stops this run after user creation.
    supplier = MockCorp(c["store"], MockSettings(_env_file=None, code_seat_limit=1000))
    unrelated = []
    for index in range(1):
        user = supplier.execute(
            c["tenant"],
            "identity.create_user",
            {"username": f"preexisting_{index}", "display_name": f"Existing {index}"},
            key=f"seed-p5-user-{index}",
            actor="seed:isolated-test",
        )
        assert user.status == 201
        uid = user.body["result"]["id"]
        mailbox = supplier.execute(
            c["tenant"],
            "identity.create_mailbox",
            {"user_id": uid, "email": "p5_emp@example.com"},
            key=f"seed-p5-mailbox-{index}",
            actor="seed:isolated-test",
        )
        assert mailbox.status == 201
        unrelated.append(uid)
    await c["jobs"].run(row["id"])
    response = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("emp"))
    assert response.status_code == 200, response.text
    failed = response.json()
    assert failed["status"] == "blocked", failed
    steps = failed["execution"]["steps"]
    assert len([step for step in steps if step["status"] == "succeeded"]) == 1, steps
    assert any(step["step_id"] == "p1_mail" and step["status"] != "succeeded" for step in steps), (
        steps
    )
    oplog = c["store"].oplog(c["tenant"], limit=500)["items"]
    assert any(
        item["operation"] == "identity.create_mailbox"
        and item["error_code"] == "mailboxes_already_exists"
        for item in oplog
    ), oplog
    uid = next(step["result"]["id"] for step in steps if step["step_id"] == "p1_user")
    state = c["store"].snapshot(c["tenant"])
    assert state["users"][uid]["active"]
    assert len(state["mailboxes"]) == 1 and not state["tickets"] and not state["members"]
    return row, uid, unrelated


async def verify_absent_system_accounts(c):
    # A trusted registry assertion is explicit fixture evidence for these absent
    # systems. Missing mappings alone must never be changed into confirmed_none.
    for system in ("code", "ticket", "money"):
        response = await c["client"].put(
            "/v1/assets/coverage",
            headers=auth("security"),
            json={
                "person_id": "emp",
                "system": system,
                "status": "confirmed_none",
                "expected_version": 0,
            },
        )
        assert response.status_code == 200, response.text


async def prepare(c, source_id):
    response = await c["client"].post(
        f"/v1/onboarding/requests/{source_id}/rollback/prepare",
        headers=auth("security"),
        json={},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_failed_onboarding_prepares_independent_receipt_bounded_rollback(closed):
    c = closed
    authority = enable_rollback_authority(c)
    row, uid, unrelated = await failed_onboarding(c)
    source_detail = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("emp"))
    assert source_detail.status_code == 200, source_detail.text
    source_before = source_detail.json()
    before = c["store"].snapshot(c["tenant"])
    await verify_absent_system_accounts(c)

    # Preparation collects fresh, four-system, bounded MCP facts. It must not
    # itself revoke resources or reuse the forward execution approval.
    prepared = await prepare(c, row["id"])
    assert prepared["status"] == "awaiting_independent_confirmation", prepared
    assert prepared["preview"]["ready_for_approval"], prepared
    assert c["store"].snapshot(c["tenant"]) == before
    resources = prepared["case"]["scope"]["resources"]
    assert {r["resource_id"] for r in resources} == {"account:" + uid}
    assert prepared["retained"] == []
    second = await prepare(c, row["id"])
    assert second["case"]["case_id"] == prepared["case"]["case_id"]
    assert c["store"].snapshot(c["tenant"]) == before

    preview = second["preview"]
    response = await c["client"].post(
        "/v1/access-lifecycle/requests",
        headers={**auth("security"), "Idempotency-Key": str(uuid4())},
        json={
            **second["request"],
            "auto_execute": True,
            "confirmed_plan_digest": preview["confirmation_digest"],
            "auto_confirmation": preview["auto_confirmation"],
        },
    )
    assert response.status_code == 200, response.text
    reverse = response.json()
    assert reverse["id"] != row["id"]
    assert reverse["current_gate"] == "identity", reverse
    assert c["store"].snapshot(c["tenant"]) == before
    assert (await decide(c, reverse, "security", "identity")).status_code == 403
    approved = await decide(c, reverse, "hr", "identity")
    assert approved.status_code == 200, approved.text
    await c["jobs"].run(reverse["id"])
    response = await c["client"].get(
        f"/v1/approval-requests/{reverse['id']}", headers=auth("security")
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "succeeded", result
    after = c["store"].snapshot(c["tenant"])
    assert not after["users"][uid]["active"]
    assert after["mailboxes"] == before["mailboxes"]
    assert after["members"] == before["members"]
    assert all(after["users"][user] == before["users"][user] for user in unrelated)
    assert after["balance_cents"] == before["balance_cents"]
    assert after["tickets"] == before["tickets"]
    reverse_steps = result["execution"]["steps"]
    assert len(reverse_steps) == 1 and reverse_steps[0]["status"] == "succeeded"
    async with c["service"].connection() as conn:
        receipt = await (
            await conn.execute(
                "SELECT response FROM mockcorp_receipts WHERE tenant=%s AND key=%s",
                (c["tenant"], reverse_steps[0]["key"]),
            )
        ).fetchone()
        effects = await (
            await conn.execute(
                "SELECT operation FROM mockcorp_asset_effects WHERE tenant=%s AND receipt_key=%s",
                (c["tenant"], reverse_steps[0]["key"]),
            )
        ).fetchall()
        source = await c["service"].row(conn, row["id"], authority)
    assert receipt["response"]["operation"] == "identity.soft_disable"
    assert [effect["operation"] for effect in effects] == ["identity.soft_disable"]
    assert source["status"] == "blocked"
    own_source = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("emp"))
    assert own_source.status_code == 200, own_source.text
    refreshed = own_source.json()
    assert refreshed["status"] == source_before["status"] == "blocked"
    assert refreshed["snapshot"] == source_before["snapshot"]
    assert refreshed["plan_hash"] == source_before["plan_hash"]
    assert refreshed["execution"] == source_before["execution"]
    related = refreshed["related_rollbacks"]
    assert len(related) == 1, related
    assert related[0]["request_id"] == reverse["id"]
    assert related[0]["status"] == "succeeded"
    assert related[0]["person_id"] == "emp"
    assert related[0]["resources"] == [{"system": "identity", "resource_id": "account:" + uid}]
    confirmed = related[0]["confirmed_steps"]
    assert len(confirmed) == 1
    assert confirmed[0] == {
        "step_id": reverse_steps[0]["step_id"],
        "operation": "identity.soft_disable",
        "status": "succeeded",
        "receipt_key": reverse_steps[0]["key"],
        "system": "identity",
        "resource_id": "account:" + uid,
        "outcome": "inactive",
    }
    source_events = await c["client"].get(
        f"/v1/approval-requests/{row['id']}/events", headers=auth("emp")
    )
    assert source_events.status_code == 200, source_events.text
    completed = [e for e in source_events.json()["items"] if e["status"] == "rollback_completed"]
    assert len(completed) == 1
    assert completed[0]["summary"]["rollback_request_id"] == reverse["id"]
    assert completed[0]["summary"]["confirmed_steps"] == confirmed
    forbidden = await c["client"].get(
        f"/v1/approval-requests/{row['id']}/events", headers=auth("other")
    )
    assert forbidden.status_code in {403, 404}
    await c["jobs"].run(reverse["id"])
    assert c["store"].snapshot(c["tenant"]) == after
    repeated_events = await c["client"].get(
        f"/v1/approval-requests/{row['id']}/events", headers=auth("emp")
    )
    assert repeated_events.status_code == 200
    assert repeated_events.json() == source_events.json()


async def test_failed_onboarding_missing_coverage_blocks_and_employee_cannot_prepare(closed):
    c = closed
    enable_rollback_authority(c)
    row, uid, _ = await failed_onboarding(c)
    before = c["store"].snapshot(c["tenant"])
    denied = await c["client"].post(
        f"/v1/onboarding/requests/{row['id']}/rollback/prepare",
        headers=auth("emp"),
        json={},
    )
    assert denied.status_code == 403, denied.text
    assert denied.json()["detail"] == "lifecycle_case_authority_required"
    prepared = await prepare(c, row["id"])
    assert prepared["status"] == "blocked", prepared
    assert not prepared["preview"]["ready_for_approval"]
    assert any("incomplete_snapshot:" in item for item in prepared["unknown"]), prepared
    assert c["store"].snapshot(c["tenant"]) == before
    assert before["users"][uid]["active"]
    source = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("emp"))
    assert source.status_code == 200
    assert len(source.json()["related_rollbacks"]) == 1
    assert source.json()["related_rollbacks"][0]["status"] == "rollback_blocked"
    assert source.json()["related_rollbacks"][0]["confirmed_steps"] == []
