"""D2 real PostgreSQL/OPA, real business services; ASGI API/provider transport."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from core.assistant.service import Conversations
from core.errors import ApprovalError

from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement, quote

__all__ = ["closed", "opa_server", "procurement"]

pytestmark = pytest.mark.integration
BASE = "/v1/assistant/conversations"


async def test_committed_response_loss_uses_original_key(closed, monkeypatch):
    import httpx

    c = closed
    sid = await new(c)
    p = await plan(c, sid)
    confirmation = await confirm(c, sid, p)
    key = str(uuid4())
    original = Conversations.submit

    async def lost(self, *args, **kwargs):
        await original(self, *args, **kwargs)
        raise httpx.ReadError("injected_after_commit_response_loss")

    with monkeypatch.context() as patch:
        patch.setattr(Conversations, "submit", lost)
        with pytest.raises(httpx.ReadError):
            await commit(c, sid, confirmation, key)
    recovered = ok(await c["client"].get(BASE + f"/{sid}/submissions/{key}", headers=auth("emp")))
    assert ok(await commit(c, sid, confirmation, key)) == recovered
    async with c["service"].connection() as conn:
        assert (
            await (
                await conn.execute(
                    "SELECT count(*) AS n FROM personnel_requests WHERE tenant=%s", (c["tenant"],)
                )
            ).fetchone()
        )["n"] == 1


async def test_turn_key_survives_display_window_and_proposal_idempotency(closed):
    c = closed
    sid = await new(c)
    original = {"turn_key": str(uuid4()), "expected_version": 0, "content": "第一轮"}
    ok(await post(c, f"/{sid}/turns", original))
    for version in range(1, 51):
        ok(
            await post(
                c,
                f"/{sid}/turns",
                {
                    "turn_key": str(uuid4()),
                    "expected_version": version,
                    "content": f"需求 {version}",
                },
            )
        )
    assert ok(await post(c, f"/{sid}/turns", original))["version"] == 1
    view = ok(await c["client"].get(BASE + "/" + sid, headers=auth("emp")))
    assert view["version"] == 51 and len(view["turns"]) == 50
    body = {"proposal_key": str(uuid4()), "expected_version": 51, "request": personnel_body()}
    responses = await asyncio.gather(
        post(c, f"/{sid}/proposals", body), post(c, f"/{sid}/proposals", body)
    )
    assert [r.status_code for r in responses] == [200, 200]
    assert {r.json()["revision"] for r in responses} == {1}
    assert (
        await post(
            c, f"/{sid}/proposals", {**body, "request": {**body["request"], "text": "不同内容"}}
        )
    ).status_code == 409


async def test_creation_key_is_scoped_and_recoverable(closed):
    c = closed
    key = str(uuid4())
    result = ok(await post(c, "", {"business_type": "offboarding"}, key=key))
    assert ok(await post(c, "", {"business_type": "offboarding"}, key=key)) == result
    assert (await post(c, "", {"business_type": "role_change"}, key=key)).status_code == 409
    assert (
        ok(await post(c, "", {"business_type": "offboarding"}, "peer", key))["id"] != result["id"]
    )


async def post(c, path, body, who="emp", key=None):
    return await c["client"].post(
        BASE + path, json=body, headers={**auth(who), "Idempotency-Key": key or str(uuid4())}
    )


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


async def new(c, business="offboarding", who="emp"):
    return ok(await post(c, "", {"business_type": business}, who))["id"]


def personnel_body():
    return {
        "business_type": "offboarding",
        "target_person_id": "emp",
        "text": "本人离职交接",
        "proposed_effective_at": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
        "auto_execute": True,
    }


async def plan(c, sid, body=None, version=0, who="emp"):
    return ok(
        await post(
            c,
            f"/{sid}/proposals",
            {
                "proposal_key": str(uuid4()),
                "expected_version": version,
                "request": body or personnel_body(),
            },
            who,
        )
    )


async def confirm(c, sid, p, who="emp"):
    return ok(
        await post(
            c,
            f"/{sid}/confirmations",
            {
                "confirmation_key": str(uuid4()),
                "expected_version": p["version"],
                "revision": p["revision"],
                "proposal_digest": p["proposal_digest"],
            },
            who,
        )
    )


async def commit(c, sid, conf, key=None):
    return await post(
        c, f"/{sid}/submissions", {"confirmation_id": conf["confirmation_id"]}, key=key
    )


async def test_owned_tenant_scope_and_legacy_protocol(closed):
    c = closed
    sid = await new(c)
    for who in ("peer", "hr", "admin", "other"):
        r = await c["client"].get(BASE + "/" + sid, headers=auth(who))
        assert r.status_code == 404
        assert not ok(await c["client"].get(BASE, headers=auth(who)))["items"]
    alien = c["subjects"]["emp"].model_copy(update={"tenant": "another-tenant"})
    with pytest.raises(ApprovalError) as exc:
        await Conversations(c["service"]).get(alien, sid)
    assert exc.value.status == 404
    r = await c["client"].get("/v1/memory/sessions/" + sid, headers=auth("emp"))
    assert r.status_code == 409, r.text
    legacy = ok(await c["client"].post("/v1/memory/sessions", headers=auth("emp")))
    assert (
        await c["client"].get(BASE + "/" + legacy["id"], headers=auth("emp"))
    ).status_code == 409
    assert (await post(c, "", {"business_type": "onboarding"}, "finance")).status_code == 403
    await new(c, "procurement", "finance")
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE org_members SET active=false WHERE tenant=%s AND id='emp'", (c["tenant"],)
        )
    assert (await c["client"].get(BASE + "/" + sid, headers=auth("emp"))).status_code == 403


async def test_turn_cas_retry_provenance_and_events(closed):
    c = closed
    sid = await new(c)
    body = {
        "turn_key": str(uuid4()),
        "expected_version": 0,
        "content": "联系 a@example.com",
        "facts": {"intent": "offboarding"},
    }
    responses = await asyncio.gather(post(c, f"/{sid}/turns", body), post(c, f"/{sid}/turns", body))
    assert [r.status_code for r in responses] == [200, 200]
    assert {r.json()["version"] for r in responses} == {1}
    assert (await post(c, f"/{sid}/turns", {**body, "content": "改"})).status_code == 409
    attempts = [
        {**body, "turn_key": str(uuid4()), "expected_version": 1, "content": text}
        for text in ("甲", "乙")
    ]
    responses = await asyncio.gather(*(post(c, f"/{sid}/turns", b) for b in attempts))
    assert sorted(r.status_code for r in responses) == [200, 409]
    view = ok(await c["client"].get(BASE + "/" + sid, headers=auth("emp")))
    assert view["version"] == 2 and len(view["turns"]) == 2
    assert "a@example.com" not in str(view)
    assert view["turns"][0]["provenance"]["intent"]["kind"] == "user_turn"
    events = ok(await c["client"].get(BASE + f"/{sid}/events?limit=1", headers=auth("emp")))
    assert events["has_more"] and events["next_cursor"] == 1
    assert (
        await post(
            c,
            f"/{sid}/turns",
            {**body, "turn_key": str(uuid4()), "expected_version": 2, "content": "Bearer secret"},
        )
    ).status_code == 422


async def test_versions_digest_expiry_and_immutable_history(closed):
    c = closed
    sid = await new(c)
    p = await plan(c, sid)
    conf = await confirm(c, sid, p)
    bad = {
        "confirmation_key": str(uuid4()),
        "expected_version": 1,
        "revision": 1,
        "proposal_digest": "0" * 64,
    }
    assert (await post(c, f"/{sid}/confirmations", bad)).status_code == 409
    async with c["service"].connection() as conn:
        with pytest.raises(Exception, match="assistant_proposal_immutable"):
            async with conn.transaction():
                await conn.execute(
                    "UPDATE assistant_proposals SET digest=%s WHERE session_id=%s", ("0" * 64, sid)
                )
        await conn.execute(
            "UPDATE assistant_confirmations SET expires_at=now()-interval '1 second' WHERE "
            "session_id=%s",
            (sid,),
        )
    assert (await commit(c, sid, conf)).status_code == 409
    p2 = await plan(c, sid, {**personnel_body(), "text": "更改生效申请"}, version=1)
    assert p2["revision"] == 2 and p2["proposal_digest"] != p["proposal_digest"]
    assert not ok(await c["client"].get(BASE + f"/{sid}/proposals/1", headers=auth("emp")))[
        "current"
    ]
    assert (await commit(c, sid, conf)).status_code == 409
    conf2 = await confirm(c, sid, p2)
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE assistant_confirmations SET digest=%s WHERE id=%s",
            ("0" * 64, conf2["confirmation_id"]),
        )
    assert (await commit(c, sid, conf2)).status_code == 409


async def test_single_confirmation_atomic_replay_restart_and_forget(closed):
    c = closed
    sid = await new(c)
    p = await plan(c, sid)
    conf = await confirm(c, sid, p)
    assert (await confirm(c, sid, p))["confirmation_id"] == conf["confirmation_id"]
    keys = [str(uuid4()), str(uuid4())]
    results = await asyncio.gather(*(commit(c, sid, conf, k) for k in keys))
    assert sorted(r.status_code for r in results) == [200, 409]
    index = next(i for i, r in enumerate(results) if r.status_code == 200)
    row = results[index].json()
    key = keys[index]
    # Discard the first response; a new service facade recovers exclusively from PostgreSQL.
    recovered = await Conversations(c["service"]).recover(c["subjects"]["emp"], sid, key)
    assert recovered == row
    assert ok(await commit(c, sid, conf, key)) == row
    ok(await c["client"].delete(BASE + "/" + sid, headers=auth("emp")))
    assert (await c["client"].get(BASE + "/" + sid, headers=auth("emp"))).status_code == 410
    assert ok(await commit(c, sid, conf, key)) == row
    async with c["service"].connection() as conn:
        assert (
            await (
                await conn.execute(
                    "SELECT count(*) AS n FROM personnel_requests WHERE tenant=%s", (c["tenant"],)
                )
            ).fetchone()
        )["n"] == 1
        assert (
            await (
                await conn.execute(
                    "SELECT count(*) AS n FROM assistant_proposals WHERE session_id=%s", (sid,)
                )
            ).fetchone()
        )["n"] == 0
        assert (
            await (
                await conn.execute(
                    "SELECT count(*) AS n FROM assistant_submissions WHERE session_id=%s", (sid,)
                )
            ).fetchone()
        )["n"] == 1


async def test_audit_failure_rolls_back_original_request_and_confirmation(closed, monkeypatch):
    c = closed
    sid = await new(c)
    p = await plan(c, sid)
    conf = await confirm(c, sid, p)
    key = str(uuid4())
    original = c["service"].audit.append

    async def failing(conn, tenant, actor, action, *args, **kwargs):
        if action == "assistant.submitted":
            raise ApprovalError(503, "d2_injected_audit_failure")
        return await original(conn, tenant, actor, action, *args, **kwargs)

    monkeypatch.setattr(c["service"].audit, "append", failing)
    assert (await commit(c, sid, conf, key)).status_code == 503
    async with c["service"].connection() as conn:
        assert (
            await (
                await conn.execute(
                    "SELECT count(*) AS n FROM personnel_requests WHERE tenant=%s", (c["tenant"],)
                )
            ).fetchone()
        )["n"] == 0
        assert (
            await (
                await conn.execute(
                    "SELECT count(*) AS n FROM assistant_submissions WHERE session_id=%s", (sid,)
                )
            ).fetchone()
        )["n"] == 0
    monkeypatch.setattr(c["service"].audit, "append", original)
    assert ok(await commit(c, sid, conf, key))["request_ref"]["kind"] == "personnel"


async def test_procurement_original_approval_and_changed_policy(procurement):
    c = procurement
    sid = await new(c, "procurement")
    q = ok(await quote(c, "ci-seat", 1))
    body = {
        "lines": [
            {"item_id": "ci-seat", "quantity": 1, "assignee_ids": ["emp"], "quote": q["quote"]}
        ],
        "purpose": "研发工具",
        "text": "采购",
        "expected_total_cents": q["total_cents"],
    }
    p = await plan(c, sid, body)
    conf = await confirm(c, sid, p)
    assert "quote" not in p["request"]["lines"][0]
    key = str(uuid4())
    result = ok(await commit(c, sid, conf, key))
    assert result["request_ref"]["kind"] == "approval"
    assert ok(await commit(c, sid, conf, key)) == result
    # A separate unsubmitted conversation must revalidate the current threshold.
    sid2 = await new(c, "procurement")
    p2 = await plan(c, sid2, body)
    conf2 = await confirm(c, sid2, p2)
    # Use the actual public policy API rather than modifying an approved snapshot.
    response = await c["client"].post(
        "/v1/procurement/threshold",
        headers=auth("finance"),
        json={"threshold_cents": 600000, "reason": "D2 scope verification"},
    )
    assert response.status_code == 200, response.text
    assert (await commit(c, sid2, conf2)).status_code == 409


async def test_p5_original_preview_and_submission(closed):
    from tests.test_p5_onboarding_integration import p5_body

    c = closed
    body, _ = await p5_body(c)
    sid = await new(c, "onboarding")
    p = await plan(c, sid, body)
    conf = await confirm(c, sid, p)
    assert ok(await commit(c, sid, conf))["request_ref"]["kind"] == "approval"


async def test_role_scope_clipping_and_expiry_cleanup(closed):
    c = closed
    sid = await new(c)
    ok(
        await post(
            c,
            f"/{sid}/turns",
            {"turn_key": str(uuid4()), "expected_version": 0, "content": "私人说明"},
        )
    )
    changed = c["subjects"]["emp"].model_copy(update={"roles": ["team_lead"]})
    with pytest.raises(ApprovalError) as exc:
        await Conversations(c["service"]).get(changed, sid)
    assert exc.value.status == 403
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE memory_sessions SET expires_at=now()-interval '1 second' WHERE id=%s", (sid,)
        )
    assert await Conversations(c["service"]).cleanup_expired() == 1
    async with c["service"].connection() as conn:
        assert (
            await (
                await conn.execute(
                    "SELECT count(*) AS n FROM assistant_turns WHERE session_id=%s", (sid,)
                )
            ).fetchone()
        )["n"] == 0
    assert (await c["client"].get(BASE + "/" + sid, headers=auth("emp"))).status_code == 410


async def test_turn_invalidates_confirmation_and_role_change_uses_original_intake(closed):
    c = closed
    sid = await new(c, "role_change")
    body = {
        **personnel_body(),
        "business_type": "role_change",
        "target_department_id": "back",
        "target_job_role": "engineer",
    }
    p = await plan(c, sid, body)
    conf = await confirm(c, sid, p)
    ok(
        await post(
            c,
            f"/{sid}/turns",
            {"turn_key": str(uuid4()), "expected_version": 1, "content": "好，继续"},
        )
    )
    assert (await commit(c, sid, conf)).status_code == 409
    p2 = await plan(c, sid, body, version=2)
    conf2 = await confirm(c, sid, p2)
    ref = ok(await commit(c, sid, conf2))["request_ref"]
    row = ok(await c["client"].get("/v1/personnel/requests/" + ref["id"], headers=auth("emp")))
    assert row["mode"] == "role_change" and row["status"] == "waiting_hr"


async def test_correction_atomic_audit_rollback_and_one_successor(procurement, monkeypatch):
    from tests.test_p8_corrections_integration import procurement_body

    c = procurement
    body = await procurement_body(c)
    source = ok(
        await c["client"].post(
            "/v1/procurement/requests",
            json=body,
            headers={**auth("emp"), "Idempotency-Key": str(uuid4())},
        )
    )
    correction = ok(
        await c["client"].post(
            f"/v1/approval-requests/{source['id']}/return-for-correction",
            headers=auth("lead"),
            json={
                "operation_key": str(uuid4()),
                "source_version": source["plan_hash"],
                "gate_id": "procurement",
                "reason": "补用途",
                "fields": ["purpose"],
            },
        )
    )["correction"]["id"]
    sid = await new(c, "procurement")
    p = ok(
        await post(
            c,
            f"/{sid}/proposals",
            {
                "proposal_key": str(uuid4()),
                "expected_version": 0,
                "request": {**body, "purpose": "补充用途"},
                "correction_id": correction,
            },
        )
    )
    conf = await confirm(c, sid, p)
    key = str(uuid4())
    append = c["service"].audit.append

    async def fault(conn, tenant, actor, action, *args, **kwargs):
        await append(conn, tenant, actor, action, *args, **kwargs)
        if action == "assistant.submitted":
            raise ApprovalError(503, "d2_audit_after_append")

    with monkeypatch.context() as patch:
        patch.setattr(c["service"].audit, "append", fault)
        assert (await commit(c, sid, conf, key)).status_code == 503
    async with c["service"].connection() as conn:
        assert (
            await (
                await conn.execute(
                    "SELECT result_id FROM workspace_corrections WHERE id=%s", (correction,)
                )
            ).fetchone()
        )["result_id"] is None
        assert (
            await (
                await conn.execute(
                    "SELECT count(*) AS n FROM approval_requests WHERE tenant=%s", (c["tenant"],)
                )
            ).fetchone()
        )["n"] == 1
        assert (
            await (
                await conn.execute(
                    "SELECT count(*) AS n FROM audit_events WHERE tenant=%s AND "
                    "action='assistant.submitted'",
                    (c["tenant"],),
                )
            ).fetchone()
        )["n"] == 0
    result = ok(await commit(c, sid, conf, key))
    assert ok(await commit(c, sid, conf, key)) == result
    assert (await commit(c, sid, conf, str(uuid4()))).status_code == 409
    async with c["service"].connection() as conn:
        assert (
            await (
                await conn.execute(
                    "SELECT result_id FROM workspace_corrections WHERE id=%s", (correction,)
                )
            ).fetchone()
        )["result_id"] == result["request_ref"]["id"]
    child = ok(
        await c["client"].get(
            "/v1/approval-requests/" + result["request_ref"]["id"], headers=auth("emp")
        )
    )
    assert child["corrections"][0]["source_id"] == source["id"]
    assert all(not gate["decision"] for gate in child["gates"])
