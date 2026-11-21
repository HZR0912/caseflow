"""Single member expiry: actual P5 receipts and P4/MCP execution, synthetic clock elapse."""

from datetime import UTC, datetime, timedelta

import pytest
from apps.mockcorp.models import MockSettings
from apps.mockcorp.service import MockCorp
from core.access_lifecycle.personnel import stable_id

from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p5_onboarding_integration import decide, p5_body, submit

pytestmark = pytest.mark.integration
__all__ = ["closed", "opa_server"]


async def source(c, *, employee_owner=False):
    c["holder"][0] = c["holder"][0].model_copy(
        update={
            "mockcorp_transport": "mcp_stdio",
            "auth_credentials": [
                i.model_copy(
                    update={
                        "roles": [*i.roles, "security_admin"],
                        "capabilities": [*i.capabilities, "finance.preview_balance"],
                    }
                )
                if i.user_id == "finance"
                else i.model_copy(update={"capabilities": [*i.capabilities, "assets.manage"]})
                if i.user_id == "security"
                else i
                for i in c["holder"][0].auth_credentials
            ],
        }
    )
    body, _ = await p5_body(c)
    row = await submit(c, body)
    assert (await decide(c, row, "lead", "foundation")).status_code == 200
    await c["jobs"].run(row["id"])
    result = await c["client"].get("/v1/approval-requests/" + row["id"], headers=auth("emp"))
    assert result.json()["status"] == "succeeded", result.text
    provider = MockCorp(c["store"], MockSettings(_env_file=None, code_seat_limit=1000))
    user = provider.execute(
        c["tenant"],
        "identity.create_user",
        dict(username="permanent_owner", display_name="Permanent"),
        key="seed-p6-owner",
        actor="seed:isolated-test",
    )
    assert user.status == 201
    uid = user.body["result"]["id"]
    mailbox = provider.execute(
        c["tenant"],
        "identity.create_mailbox",
        dict(user_id=uid, email="permanent_owner@example.com"),
        key="seed-p6-owner-mail",
        actor="seed:isolated-test",
    )
    assert mailbox.status == 201
    invite = provider.execute(
        c["tenant"],
        "code.invite_member",
        dict(repo_id=c["refs"]["front", "repo_id"], user_id=uid, permission="read"),
        key="seed-p6-owner-member",
        actor="seed:isolated-test",
    )
    assert invite.status == 201
    for path, value in (
        (
            "accounts",
            dict(
                system="code",
                external_id="permanent-owner",
                department_id="front",
                identity_user_id=uid,
                kind="personnel",
                protected=False,
                receive_eligible=True,
                expected_version=0,
            ),
        ),
        (
            "mappings",
            dict(
                system="code", external_id="permanent-owner", person_id="lead", expected_version=0
            ),
        ),
        (
            "metadata",
            dict(
                system="code",
                resource_id=c["refs"]["front", "repo_id"],
                department_id="front",
                expected_version=0,
                facts=dict(
                    owner_account_ids=[
                        next(
                            m["user_id"]
                            for mid, m in store_members(c).items()
                            if mid != invite.body["result"]["id"]
                        )
                    ]
                    if employee_owner
                    else ["permanent-owner"],
                    ownership_complete=True,
                ),
            ),
        ),
        (
            "coverage",
            dict(person_id="emp", system="money", status="confirmed_none", expected_version=0),
        ),
    ):
        response = await c["client"].put("/v1/assets/" + path, headers=auth("security"), json=value)
        assert response.status_code == 200, response.text
    async with c["service"].connection() as conn:
        # Explicit temporal fault fixture: emulate passage beyond a short contract.
        # Does not insert grants, resources, approvals, effects or successful receipts.
        await conn.execute(
            "UPDATE onboarding_temporary_grants SET expires_at=issued_at+interval '1 second' "
            "WHERE tenant=%s AND request_id=%s",
            (c["tenant"], row["id"]),
        )
        grant = await (
            await conn.execute(
                "SELECT * FROM onboarding_temporary_grants WHERE tenant=%s AND request_id=%s",
                (c["tenant"], row["id"]),
            )
        ).fetchone()
    import asyncio

    await asyncio.sleep(1.1)
    return grant, invite.body["result"]["id"]


def store_members(c):
    return c["store"].snapshot(c["tenant"])["members"]


async def authorize(c, grant):
    response = await c["client"].post(
        f"/v1/personnel/temporary-grants/{grant['id']}/expiry-authorization",
        headers=auth("security"),
        json=dict(expected_version=grant["grant_version"]),
    )
    assert response.status_code == 200, response.text


async def test_single_permission_expiry_runs_without_second_manager_and_preserves_login(closed):
    c = closed
    grant, permanent_member = await source(c)
    await authorize(c, grant)
    due = await c["jobs"].due()
    intents = ["personnel:" + stable_id(f"expiry:{grant['id']}:{grant['grant_version']}")]
    assert intents[0] in due, due
    await c["jobs"].run(intents[0])
    response = await c["client"].get(
        "/v1/personnel/requests/" + intents[0].split(":", 1)[1], headers=auth("emp")
    )
    assert response.status_code == 200, response.text
    row = response.json()
    assert row["reason"] is None, row
    assert row["execution"] and row["execution"]["current_gate"] == "access", row
    await c["jobs"].run(row["execution"]["id"])
    after = c["store"].snapshot(c["tenant"])
    assert permanent_member in after["members"]
    assert len(after["members"]) == 1
    assert all(u["active"] for u in after["users"].values())
    assert all(m["active"] for m in after["mailboxes"].values())
    await c["jobs"].run(row["execution"]["id"])
    await c["jobs"].due()
    async with c["service"].connection() as conn:
        stored = await (
            await conn.execute(
                "SELECT status FROM onboarding_temporary_grants WHERE id=%s", (grant["id"],)
            )
        ).fetchone()
        effects = await (
            await conn.execute(
                "SELECT * FROM mockcorp_asset_effects WHERE request_id=%s",
                (row["execution"]["id"],),
            )
        ).fetchall()
    assert stored["status"] == "expired"
    assert len(effects) == 1 and effects[0]["operation"] == "code.revoke_member"


async def test_renewal_invalidates_original_expiry_intent(closed):
    c = closed
    grant, _ = await source(c)
    await authorize(c, grant)
    intents = ["personnel:" + stable_id(f"expiry:{grant['id']}:{grant['grant_version']}")]
    assert intents[0] in await c["jobs"].due()
    response = await c["client"].post(
        f"/v1/personnel/temporary-grants/{grant['id']}/renewal",
        headers=auth("security"),
        json=dict(
            expected_version=1,
            expires_at=(datetime.now(UTC) + timedelta(days=3)).isoformat(),
            reason="Approved contract extension",
        ),
    )
    assert response.status_code == 200, response.text
    assert response.json()["grant_version"] == 2
    before = c["store"].snapshot(c["tenant"])
    await c["jobs"].run(intents[0])
    assert c["store"].snapshot(c["tenant"]) == before
    response = await c["client"].get(
        "/v1/personnel/requests/" + intents[0].split(":", 1)[1], headers=auth("emp")
    )
    assert response.json()["status"] == "superseded" and not response.json()["execution"]
    assert intents[0] not in await c["jobs"].due()


async def test_renewal_cannot_extend_past_confirmed_employment_term(closed):
    c = closed
    grant, _ = await source(c)
    await authorize(c, grant)
    before = c["store"].snapshot(c["tenant"])
    response = await c["client"].post(
        f"/v1/personnel/temporary-grants/{grant['id']}/renewal",
        headers=auth("security"),
        json=dict(
            expected_version=grant["grant_version"],
            expires_at=(datetime.now(UTC) + timedelta(days=366)).isoformat(),
            reason="Cannot invent a contract extension",
        ),
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "grant_renewal_requires_current_hr_term"
    assert c["store"].snapshot(c["tenant"]) == before
    async with c["service"].connection() as conn:
        current = await (
            await conn.execute(
                "SELECT grant_version,expiry_authorization FROM onboarding_temporary_grants "
                "WHERE id=%s",
                (grant["id"],),
            )
        ).fetchone()
    assert current["grant_version"] == grant["grant_version"] and current["expiry_authorization"]
