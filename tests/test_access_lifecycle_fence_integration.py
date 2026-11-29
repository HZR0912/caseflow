"""A registered account cannot be remapped around an active personnel fence."""

import pytest
from apps.mockcorp.service import MockCorp

from tests.test_access_lifecycle_integration import advance, body_for, dry, fixture, report, submit
from tests.test_asset_inventory_integration import assets, closed, opa_server  # noqa: F401
from tests.test_p0_p1_http_closure import auth
from tests.test_p3_receipt_boundaries_integration import fresh

pytestmark = pytest.mark.integration


async def test_registration_and_grant_paths_share_personnel_fence(assets):  # noqa: F811
    c = assets
    row = await submit(c, await body_for(c, await fixture(c)))
    uid = c["asset_ids"]["users"][1]
    before = c["store"].snapshot(c["tenant"])
    changed = await c["client"].put(
        "/v1/assets/accounts",
        headers=auth("security"),
        json=dict(
            system="code",
            external_id="code-1",
            identity_user_id=c["asset_ids"]["users"][2],
            department_id="front",
            kind="personnel",
            protected=False,
            receive_eligible=True,
            expected_version=1,
        ),
    )
    assert (
        changed.status_code == 409 and changed.json()["detail"] == "lifecycle_registration_fenced"
    )
    linked = await c["client"].put(
        "/v1/assets/mappings",
        headers=auth("security"),
        json=dict(system="code", external_id="code-1", person_id="peer", expected_version=0),
    )
    assert linked.status_code == 409 and linked.json()["detail"] == "lifecycle_registration_fenced"
    supplier = MockCorp(c["store"], c["store"].settings)
    grant = supplier.execute(
        c["tenant"],
        "code.invite_member",
        dict(repo_id=c["refs"]["back", "repo_id"], user_id=uid, permission="read"),
        key="new-code-grant",
    )
    assert grant.status == 409 and grant.body["error"]["code"] == "lifecycle_grant_fenced"
    assert c["store"].snapshot(c["tenant"]) == before
    async with c["service"].connection() as conn:
        fence = await (
            await conn.execute(
                "SELECT * FROM access_lifecycle_fences WHERE tenant=%s AND subject_id='emp'",
                (c["tenant"],),
            )
        ).fetchone()
        assert fence["request_id"] == row["id"] and fence["version"] == 1 and fence["active"]
        account = await (
            await conn.execute(
                "SELECT identity_user_id FROM mockcorp_accounts WHERE tenant=%s "
                "AND system='code' AND external_id='code-1'",
                (c["tenant"],),
            )
        ).fetchone()
        assert account["identity_user_id"] == uid


async def test_confirmed_absence_cannot_hide_identity_linked_from_other_systems(assets):  # noqa: F811
    c = assets
    await fixture(c)
    uid = c["asset_ids"]["users"][1]
    retired = await c["client"].put(
        "/v1/assets/mappings",
        headers=auth("security"),
        json=dict(
            system="identity",
            external_id=uid,
            person_id="emp",
            status="retired",
            expected_version=1,
        ),
    )
    assert retired.status_code == 200, retired.text
    absent = await c["client"].put(
        "/v1/assets/coverage",
        headers=auth("security"),
        json=dict(system="identity", person_id="emp", status="confirmed_none", expected_version=0),
    )
    assert absent.status_code == 200, absent.text
    snapshot = await fresh(c)
    preview = await dry(c, await body_for(c, snapshot))
    assert "identity_mapping_missing_for_linked_account" in preview["issues"]
    assert not preview["ready_for_approval"]
    assert c["store"].snapshot(c["tenant"])["users"][uid]["active"]


async def test_receiver_qualification_is_locked_until_local_commit(assets):  # noqa: F811
    import psycopg
    from core.assets.accounts import qualified_account
    from core.tools.grant import GrantError
    from core.tools.provider_auth import _ReadConnection

    c = assets
    await fixture(c)
    with c["store"]._connect() as supplier:
        receiver = await qualified_account(
            _ReadConnection(supplier),
            c["tenant"],
            "code",
            "code-2",
            "front",
            receiver=True,
            lock=True,
        )
        assert receiver["person_active"]
        with c["store"]._connect() as external:
            external.execute("SET LOCAL lock_timeout='100ms'")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                external.execute(
                    "UPDATE org_members SET active=false WHERE tenant=%s AND id='peer'",
                    (c["tenant"],),
                )
            external.rollback()
    with c["store"]._connect() as external:
        external.execute(
            "UPDATE org_members SET active=false WHERE tenant=%s AND id='peer'", (c["tenant"],)
        )
    with c["store"]._connect() as supplier, pytest.raises(GrantError, match="unqualified"):
        await qualified_account(
            _ReadConnection(supplier),
            c["tenant"],
            "code",
            "code-2",
            "front",
            receiver=True,
            lock=True,
        )


async def test_inactive_identity_still_cleans_up_active_mailbox_and_sessions(assets):  # noqa: F811
    from psycopg.types.json import Jsonb

    c = assets
    await fixture(c)
    uid, mailbox = c["asset_ids"]["users"][1], c["asset_ids"]["mailboxes"][1]
    # External legacy state: identity already disabled, but mailbox/session cleanup was omitted.
    with c["store"]._connect() as conn:
        state = c["store"].snapshot(c["tenant"])
        state["users"][uid]["active"] = False
        conn.execute(
            "UPDATE mockcorp_state SET state=%s WHERE tenant=%s", (Jsonb(state), c["tenant"])
        )
    row = await submit(c, await body_for(c, await fresh(c)))
    assert row["gates"][-1]["gate_id"] == "identity"
    for gate in ("foundation", "access", "finance", "identity"):
        result = await advance(c, row, gate)
        assert result["status"] != "blocked", result
    state = c["store"].snapshot(c["tenant"])
    assert not state["users"][uid]["active"] and not state["mailboxes"][mailbox]["active"]
    actual = await report(c, row)
    box = next(d for d in actual["items"] if d["resource_id"] == "mailbox:" + mailbox)
    assert box["execution_status"] == "confirmed" and box["receipts"][0]["confirmed"]
    identity = next(d for d in actual["items"] if d["resource_id"] == "account:" + uid)
    assert all(s["status"] == "revoked" for s in identity["actual"]["data"]["sessions"])
