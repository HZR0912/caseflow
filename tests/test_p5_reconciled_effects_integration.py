"""A stopped run must publish committed effects before P4/P6 consume them."""

import pytest
from core.graph import stages
from core.tools.mcp_gateway import McpToolGateway

from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p5_onboarding_integration import decide, p5_body, submit

pytestmark = pytest.mark.integration
__all__ = ["closed", "opa_server"]


@pytest.mark.parametrize("operation", ["identity.create_user", "code.invite_member"])
@pytest.mark.parametrize("stop", ["cancel", "expire"])
async def test_cancel_after_committed_crash_publishes_person_and_expiry_evidence(
    closed, monkeypatch, operation, stop
):
    c = closed
    body, _ = await p5_body(c)
    row = await submit(c, body)
    assert (await decide(c, row, "lead", "foundation")).status_code == 200
    original = McpToolGateway.call

    class WorkerCrash(BaseException):
        pass

    async def crash_after_commit(gateway, step, arguments, key, *, dry_run=False):
        result = await original(gateway, step, arguments, key, dry_run=dry_run)
        if step.operation == operation and not dry_run and result.status == "succeeded":
            raise WorkerCrash()
        return result

    # The real MCP subprocess commits; only the response-to-journal boundary fails.
    with monkeypatch.context() as patch:
        patch.setattr(McpToolGateway, "call", crash_after_commit)
        with pytest.raises(WorkerCrash):
            await c["jobs"].run(row["id"])
    before = c["store"].snapshot(c["tenant"])
    assert len(before["users"]) == 1
    uid = next(iter(before["users"]))
    if stop == "cancel":
        reply = await c["client"].post(
            f"/v1/approval-requests/{row['id']}/cancel", headers=auth("emp")
        )
        assert reply.status_code == 200, reply.text
    else:
        # Inject persisted expiry without renewing the credential or receipt.
        async with c["service"].connection() as conn:
            await conn.execute(
                "UPDATE approval_gates SET expires_at=now()-interval '1 second' "
                "WHERE request_id=%s",
                (row["id"],),
            )
    await c["jobs"].run(row["id"])
    reply = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("emp"))
    assert reply.status_code == 200, reply.text
    detail = reply.json()
    assert detail["status"] == ("cancelled" if stop == "cancel" else "expired")
    assert not any(e.get("outcome_unknown") for e in detail["execution"]["steps"])
    assert c["store"].snapshot(c["tenant"]) == before
    async with c["service"].connection() as conn:
        links = await (
            await conn.execute(
                "SELECT system,person_id,external_id,status FROM asset_account_links "
                "WHERE tenant=%s AND external_id=%s ORDER BY system",
                (c["tenant"], uid),
            )
        ).fetchall()
        grants = await (
            await conn.execute(
                "SELECT * FROM onboarding_temporary_grants WHERE request_id=%s", (row["id"],)
            )
        ).fetchall()
    assert any(link["system"] == "identity" and link["person_id"] == "emp" for link in links), links
    assert all(link["person_id"] == "emp" and link["status"] == "confirmed" for link in links)
    if operation == "code.invite_member":
        assert len(grants) == 1
        assert grants[0]["external_account_id"] == uid
        assert grants[0]["source_receipt_key"] in {
            e["key"] for e in detail["execution"]["steps"] if e["status"] == "succeeded"
        }
        assert len(before["members"]) == 1
    else:
        assert grants == [] and not before["mailboxes"] and not before["members"]
    # Reconstructed wake-ups cannot duplicate evidence or remote writes.
    events = await c["client"].get(f"/v1/approval-requests/{row['id']}/events", headers=auth("emp"))
    async with c["service"].connection() as conn:
        subject = c["service"].current_subject("emp", c["tenant"])
        source = await c["service"].row(conn, row["id"], subject)
        await stages.queue(conn, source, subject)
    await c["jobs"].run(row["id"])
    repeated = await c["client"].get(
        f"/v1/approval-requests/{row['id']}/events", headers=auth("emp")
    )
    assert repeated.json() == events.json()
    assert c["store"].snapshot(c["tenant"]) == before
    async with c["service"].connection() as conn:
        count = await (
            await conn.execute(
                "SELECT count(*) AS n FROM onboarding_temporary_grants WHERE request_id=%s",
                (row["id"],),
            )
        ).fetchone()
    assert count["n"] == len(grants)


async def test_saved_journal_before_projection_crash_is_recovered_on_cancel(closed, monkeypatch):
    c = closed
    body, _ = await p5_body(c)
    row = await submit(c, body)
    assert (await decide(c, row, "lead", "foundation")).status_code == 200

    class WorkerCrash(BaseException):
        pass

    async def crash_before_projection(*args, **kwargs):
        raise WorkerCrash()

    with monkeypatch.context() as patch:
        patch.setattr(stages, "persist_onboarding_effects", crash_before_projection)
        with pytest.raises(WorkerCrash):
            await c["jobs"].run(row["id"])
    before = c["store"].snapshot(c["tenant"])
    assert len(before["members"]) == 1
    reply = await c["client"].post(f"/v1/approval-requests/{row['id']}/cancel", headers=auth("emp"))
    assert reply.status_code == 200, reply.text
    await c["jobs"].run(row["id"])
    async with c["service"].connection() as conn:
        links = await (
            await conn.execute(
                "SELECT system FROM asset_account_links WHERE tenant=%s AND person_id='emp'",
                (c["tenant"],),
            )
        ).fetchall()
        grants = await (
            await conn.execute(
                "SELECT source_receipt_key FROM onboarding_temporary_grants WHERE request_id=%s",
                (row["id"],),
            )
        ).fetchall()
    assert {link["system"] for link in links} == {"identity", "code", "ticket"}
    assert len(grants) == 1 and grants[0]["source_receipt_key"]
    assert c["store"].snapshot(c["tenant"]) == before
