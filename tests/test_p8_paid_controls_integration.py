"""Combined continuation: atomic successor, independent authority and frozen boundaries."""

import asyncio
from uuid import uuid4

import pytest
from core.errors import ApprovalError

from tests.test_p0_p1_http_closure import auth, closed, opa_server, set_inactive  # noqa: F401
from tests.test_p7_procurement_integration import decide, detail, drive, ledger
from tests.test_p7_procurement_integration import procurement as procurement
from tests.test_p8_paid_continuation_integration import approve, create, initial, return_request

pytestmark = pytest.mark.integration


async def test_combined_rule_tightening_adds_independent_finance_before_money(procurement):
    c = procurement
    parent, body = await initial(c, items=("ci-seat",))
    cid = await return_request(c, parent, "foundation")
    child, _, _ = await create(c, body, cid)
    before = c["store"].snapshot(c["tenant"])
    changed = await c["client"].post(
        "/v1/procurement/threshold",
        headers=auth("finance"),
        json={"threshold_cents": 5000, "reason": "本次续办需要更严格独立财务关"},
    )
    assert changed.status_code == 200, changed.text
    await approve(c, child, "foundation", "lead")
    await approve(c, child, "procurement", "lead")
    pending = await detail(c, child["id"])
    assert pending["status"] == "awaiting_approval" and pending["current_gate"] == "finance", (
        pending
    )
    state = c["store"].snapshot(c["tenant"])
    for key in ("orders", "seats", "balance_cents"):
        assert state[key] == before[key]
    assert await approve(c, child, "finance", "finance") == "succeeded"
    state = c["store"].snapshot(c["tenant"])
    assert len(state["orders"]) == len(state["seats"]) == 1
    assert state["balance_cents"] == before["balance_cents"] - 5500


async def test_combined_successor_audit_rollback_and_different_key_race(procurement, monkeypatch):
    c = procurement
    parent, body = await initial(c)
    cid = await return_request(c, parent, "foundation")
    before = c["store"].snapshot(c["tenant"])
    headers = {**auth("emp"), "Correction-Id": cid}
    preview = await c["client"].post("/v1/plans/preview", headers=headers, json=body)
    assert preview.status_code == 200, preview.text
    body = {
        **body,
        "auto_execute": True,
        "confirmed_plan_digest": preview.json()["confirmation_digest"],
        "auto_confirmation": preview.json()["auto_confirmation"],
    }
    append = c["service"].audit.append

    async def fail(conn, tenant, actor, action, *args, **kwargs):
        await append(conn, tenant, actor, action, *args, **kwargs)
        if action == "workspace.correction_submitted":
            raise ApprovalError(503, "injected_audit_failure")

    with monkeypatch.context() as patch:
        patch.setattr(c["service"].audit, "append", fail)
        failed = await c["client"].post(
            "/v1/approval-requests", headers={**headers, "Idempotency-Key": str(uuid4())}, json=body
        )
    assert failed.status_code == 503, failed.text
    async with c["service"].connection() as conn:
        count = await (
            await conn.execute(
                "SELECT count(*) AS n FROM approval_requests WHERE tenant=%s", (c["tenant"],)
            )
        ).fetchone()
        correction = await (
            await conn.execute("SELECT result_id FROM workspace_corrections WHERE id=%s", (cid,))
        ).fetchone()
    assert count["n"] == 1 and correction["result_id"] is None
    replies = await asyncio.gather(
        *[
            c["client"].post(
                "/v1/approval-requests",
                headers={**headers, "Idempotency-Key": str(uuid4())},
                json=body,
            )
            for _ in range(2)
        ]
    )
    assert sorted(r.status_code for r in replies) == [200, 409], [r.text for r in replies]
    child = next(r.json() for r in replies if r.status_code == 200)
    assert c["store"].snapshot(c["tenant"]) == before
    for gate, actor in (("foundation", "lead"), ("procurement", "lead"), ("finance", "finance")):
        await approve(c, child, gate, actor)
    assert (await detail(c, child["id"]))["status"] == "succeeded"
    assert len(c["store"].snapshot(c["tenant"])["orders"]) == 2
    assert len([e for e in (await ledger(c))["items"] if e["entry_type"] == "purchase"]) == 2


@pytest.mark.parametrize(
    "stop", ["revoked", "cancelled", "expired", "tampered", "same_actor", "resource_changed"]
)
async def test_combined_new_approvals_stop_current_unsafe_writes(procurement, stop):
    c = procurement
    if stop == "same_actor":
        # Use the real department leader with finance authority; a role label alone
        # is deliberately insufficient for the procurement business gate.
        settings = c["holder"][0]
        c["holder"][0] = settings.model_copy(
            update={
                "auth_credentials": [
                    item.model_copy(
                        update={
                            "roles": [*item.roles, "finance"],
                            "capabilities": [
                                *item.capabilities,
                                "procurement.approve_high_amount",
                            ],
                            "approval_limit_cents": 2000000,
                        }
                    )
                    if item.user_id == "lead"
                    else item
                    for item in settings.auth_credentials
                ]
            }
        )
    parent, body = await initial(c)
    await approve(c, parent, "foundation", "lead")
    await approve(c, parent, "procurement", "lead")
    cid = await return_request(c, parent, "finance")
    child, _, _ = await create(c, body, cid)
    await approve(c, child, "foundation", "lead")
    await approve(c, child, "procurement", "lead")
    before = c["store"].snapshot(c["tenant"])
    if stop == "same_actor":
        denied = await decide(c, child["id"], child["plan_hash"], "finance", "lead")
        assert denied.status_code == 403, denied.text
    else:
        accepted = await decide(c, child["id"], child["plan_hash"], "finance", "finance")
        assert accepted.status_code == 200, accepted.text
        replay = await decide(c, child["id"], child["plan_hash"], "finance", "finance")
        assert replay.status_code in {200, 409}, replay.text
        if stop == "revoked":
            await set_inactive(c, "finance")
        elif stop == "resource_changed":
            from tests.test_mcp_asset_versions_integration import external_edit

            user = next(u for u in before["users"].values() if u["username"] == "paid_continuation")
            external_edit(c, "users", user["id"], {**user, "active": False})
            before = c["store"].snapshot(c["tenant"])
        elif stop == "cancelled":
            cancelled = await c["client"].post(
                f"/v1/approval-requests/{child['id']}/cancellation",
                headers=auth("emp"),
                json=dict(
                    operation_id=str(uuid4()), plan_hash=child["plan_hash"], reason="停止剩余采购"
                ),
            )
            assert cancelled.status_code == 200, cancelled.text
        else:
            # Fault injection only: expired clock / corrupted frozen hash; never creates success.
            async with c["service"].connection() as conn:
                if stop == "expired":
                    await conn.execute(
                        "UPDATE approval_requests SET expires_at=now()-interval '1 second' "
                        "WHERE id=%s",
                        (child["id"],),
                    )
                else:
                    await conn.execute(
                        "UPDATE approval_requests SET plan_hash=%s WHERE id=%s",
                        ("0" * 64, child["id"]),
                    )
        try:
            await drive(c, child["id"])
        except ApprovalError as exc:
            assert exc.status in {403, 409}
    assert c["store"].snapshot(c["tenant"]) == before
    assert not [i for i in (await ledger(c, "admin"))["items"] if i["entry_type"] == "purchase"]
