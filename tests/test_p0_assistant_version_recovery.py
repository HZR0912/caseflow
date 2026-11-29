"""P0 tests for authenticated 409/503 assistant version & recovery contracts."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import httpx
import psycopg
import pytest
from apps.api.assistant import router as assistant_router
from apps.api.auth import get_current_subject
from core.assistant.adapters import Adapters
from core.assistant.service import Conversations
from core.errors import ApprovalError
from core.policy.opa_client import PolicySubject
from fastapi import FastAPI, Request

from tests.test_d2_assistant_integration import BASE, new, ok, personnel_body, post
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement, quote

__all__ = ["closed", "opa_server", "procurement"]


def _subject(user_id: str = "emp") -> PolicySubject:
    return PolicySubject(
        id=user_id,
        role="employee",
        tenant="t1",
        roles=("employee",),
        department_id="eng",
        managed_departments=(),
        capabilities=("procurement:create",),
        approval_limit_cents=0,
        active=True,
    )


class _StubConversations:
    def __init__(self, *, error: ApprovalError | None = None, state: dict | None = None):
        self._error = error
        self._state = state
        self.state_calls = 0

    async def turn(self, subject, sid, body):
        if self._error is not None:
            raise self._error
        return {
            "turn_key": str(body.turn_key),
            "version": body.expected_version + 1,
            "replayed": False,
        }

    async def propose(self, subject, sid, body):
        if self._error is not None:
            raise self._error
        return {"revision": 1, "version": body.expected_version + 1}

    async def current_state(self, subject, sid, *, fallback=None):
        self.state_calls += 1
        return self._state


def _unit_app(stub: _StubConversations, *, authenticated: bool = True) -> FastAPI:
    from apps.api.assistant import conversations as conversations_dep

    app = FastAPI()
    app.include_router(assistant_router)
    if authenticated:
        subj = _subject()

        async def _fake_subject():
            return subj

        async def _dep(request: Request):
            request.state.assistant_subject = subj
            request.state.assistant_service = stub
            return stub

        app.dependency_overrides[get_current_subject] = _fake_subject
        app.dependency_overrides[conversations_dep] = _dep
    return app


async def test_unit_unauthenticated_401_never_leaks_version():
    sid = str(uuid4())
    stub = _StubConversations(
        error=ApprovalError(409, "assistant_version_conflict_reload_required"),
        state={"current_version": 5, "current_revision": 2},
    )
    app = _unit_app(stub, authenticated=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            f"{BASE}/{sid}/turns",
            json={"turn_key": str(uuid4()), "expected_version": 1, "content": "hi"},
        )
    assert resp.status_code == 401
    body = resp.json()
    assert "current_version" not in body
    assert "current_revision" not in body
    assert stub.state_calls == 0


async def test_unit_409_returns_current_version_and_revision_at_top_and_recovery():
    sid = str(uuid4())
    stub = _StubConversations(
        error=ApprovalError(409, "assistant_version_conflict_reload_required"),
        state={"current_version": 2, "current_revision": 1},
    )
    app = _unit_app(stub)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            f"{BASE}/{sid}/turns",
            json={"turn_key": str(uuid4()), "expected_version": 1, "content": "hi"},
        )
    assert resp.status_code == 409
    body = resp.json()
    assert body == {
        "detail": "assistant_version_conflict_reload_required",
        "current_version": 2,
        "current_revision": 1,
        "recovery": {
            "action": "reload_current_version",
            "never_replace_idempotency_key": True,
            "current_version": 2,
            "current_revision": 1,
        },
    }
    assert stub.state_calls == 1


async def test_unit_503_returns_current_version_and_recovery_without_revision():
    sid = str(uuid4())
    stub = _StubConversations(
        error=ApprovalError(503, "assistant_procurement_preview_unavailable"),
        state={"current_version": 2, "current_revision": None},
    )
    app = _unit_app(stub)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            f"{BASE}/{sid}/proposals",
            json={
                "proposal_key": str(uuid4()),
                "expected_version": 2,
                "request": {"text": "buy"},
            },
        )
    assert resp.status_code == 503
    body = resp.json()
    assert body == {
        "detail": "assistant_procurement_preview_unavailable",
        "current_version": 2,
        "current_revision": None,
        "recovery": {
            "action": "recover_or_retry_with_original_key",
            "never_replace_idempotency_key": True,
            "current_version": 2,
            "current_revision": None,
        },
    }
    assert stub.state_calls == 1


@pytest.mark.parametrize(
    "status,detail",
    [
        (403, "assistant_business_scope_revoked"),
        (404, "assistant_conversation_not_found"),
        (410, "assistant_conversation_gone"),
    ],
)
async def test_unit_authz_or_gone_errors_never_leak_version(status, detail):
    sid = str(uuid4())
    stub = _StubConversations(
        error=ApprovalError(status, detail),
        state={"current_version": 9, "current_revision": 3},
    )
    app = _unit_app(stub)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            f"{BASE}/{sid}/turns",
            json={"turn_key": str(uuid4()), "expected_version": 1, "content": "hi"},
        )
    assert resp.status_code == status
    body = resp.json()
    assert body == {
        "detail": detail,
        "recovery": {
            "action": "clear_private_view_and_revalidate_identity",
            "never_replace_idempotency_key": True,
        },
    }
    assert "current_version" not in body
    assert "current_revision" not in body
    assert stub.state_calls == 0


async def test_unit_current_state_fallback_only_on_db_error_not_authz_error():
    class _FailingApprovals:
        def __init__(self, exc):
            self._exc = exc

        def connection(self):
            exc = self._exc

            class _CM:
                async def __aenter__(self):
                    raise exc

                async def __aexit__(self, *args):
                    return False

            return _CM()

    fallback = {"current_version": 2, "current_revision": None}
    conv_db = Conversations(_FailingApprovals(psycopg.OperationalError("down")))
    assert await conv_db.current_state(_subject(), str(uuid4()), fallback=fallback) == fallback

    conv_auth = Conversations(_FailingApprovals(ApprovalError(403, "scope_changed")))
    assert await conv_auth.current_state(_subject(), str(uuid4()), fallback=fallback) is None


@pytest.mark.integration
async def test_integration_v1_to_v2_stale_submit_409_returns_current_version_and_revision(closed):
    c = closed
    sid = await new(c)
    ok(
        await post(
            c, f"/{sid}/turns", {"turn_key": str(uuid4()), "expected_version": 0, "content": "v1"}
        )
    )
    ok(
        await post(
            c, f"/{sid}/turns", {"turn_key": str(uuid4()), "expected_version": 1, "content": "v2"}
        )
    )

    # Stale turn with expected_version=1 must return 409 with current_version=2
    stale_turn = await post(
        c, f"/{sid}/turns", {"turn_key": str(uuid4()), "expected_version": 1, "content": "stale"}
    )
    assert stale_turn.status_code == 409
    body = stale_turn.json()
    assert body["detail"] == "assistant_version_conflict_reload_required"
    assert body["current_version"] == 2
    assert body["current_revision"] is None
    assert body["recovery"] == {
        "action": "reload_current_version",
        "never_replace_idempotency_key": True,
        "current_version": 2,
        "current_revision": None,
    }

    # Stale proposal with expected_version=1 must also return 409 with current_version=2
    stale_prop = await post(
        c,
        f"/{sid}/proposals",
        {"proposal_key": str(uuid4()), "expected_version": 1, "request": personnel_body()},
    )
    assert stale_prop.status_code == 409
    assert stale_prop.json()["current_version"] == 2
    assert stale_prop.json()["recovery"]["current_version"] == 2

    # Advance to v3 with proposal revision 1; stale turn with expected_version=2
    # returns current_version=3 and current_revision=1.
    created = ok(
        await post(
            c,
            f"/{sid}/proposals",
            {"proposal_key": str(uuid4()), "expected_version": 2, "request": personnel_body()},
        )
    )
    assert created["version"] == 3 and created["revision"] == 1
    stale_after_prop = await post(
        c, f"/{sid}/turns", {"turn_key": str(uuid4()), "expected_version": 2, "content": "stale2"}
    )
    assert stale_after_prop.status_code == 409
    body2 = stale_after_prop.json()
    assert body2["current_version"] == 3
    assert body2["current_revision"] == 1
    assert body2["recovery"]["current_version"] == 3
    assert body2["recovery"]["current_revision"] == 1


@pytest.mark.integration
async def test_integration_preview_503_returns_current_version_and_leaves_no_dirty_writes(
    procurement, monkeypatch
):
    c = procurement
    q = ok(await quote(c, "ci-seat", 1, "emp"))
    sid = ok(await post(c, "", {"business_type": "procurement"}, "emp"))["id"]
    ok(
        await post(
            c,
            f"/{sid}/turns",
            {"turn_key": str(uuid4()), "expected_version": 0, "content": "v1"},
            "emp",
        )
    )
    ok(
        await post(
            c,
            f"/{sid}/turns",
            {"turn_key": str(uuid4()), "expected_version": 1, "content": "v2"},
            "emp",
        )
    )

    proposal_key = str(uuid4())
    proposal_body = {
        "proposal_key": proposal_key,
        "expected_version": 2,
        "request": {
            "text": "采购",
            "purpose": "CI 工具",
            "lines": [
                {"item_id": "ci-seat", "quantity": 1, "assignee_ids": ["emp"], "quote": q["quote"]}
            ],
            "expected_total_cents": 5500,
        },
    }

    async def fail_preview(self, *args, **kwargs):
        raise ApprovalError(503, "assistant_procurement_preview_unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(Adapters, "prepare", fail_preview)
        resp = await post(c, f"/{sid}/proposals", proposal_body, "emp")

    assert resp.status_code == 503
    body = resp.json()
    assert body == {
        "detail": "assistant_procurement_preview_unavailable",
        "current_version": 2,
        "current_revision": None,
        "recovery": {
            "action": "recover_or_retry_with_original_key",
            "never_replace_idempotency_key": True,
            "current_version": 2,
            "current_revision": None,
        },
    }

    # Verify zero dirty writes in DB after 503
    view = ok(await c["client"].get(f"{BASE}/{sid}", headers=auth("emp")))
    assert view["version"] == 2
    assert view["current_revision"] is None
    assert view["proposals"] == []

    # Retrying with the exact same proposal_key and expected_version=2
    # after recovery succeeds cleanly.
    recovered = ok(await post(c, f"/{sid}/proposals", proposal_body, "emp"))
    assert recovered["revision"] == 1
    assert recovered["version"] == 3
    # Idempotent replay does not create duplicate proposal or bump version
    replayed = ok(await post(c, f"/{sid}/proposals", proposal_body, "emp"))
    assert replayed["revision"] == 1
    assert replayed["version"] == 3


@pytest.mark.integration
async def test_integration_unauthenticated_and_cross_user_never_leak_version(closed):
    c = closed
    sid = await new(c)
    ok(
        await post(
            c, f"/{sid}/turns", {"turn_key": str(uuid4()), "expected_version": 0, "content": "v1"}
        )
    )

    # Missing credentials -> 401, no version leaked
    unauth = await c["client"].post(
        f"{BASE}/{sid}/turns",
        json={"turn_key": str(uuid4()), "expected_version": 0, "content": "no-auth"},
    )
    assert unauth.status_code == 401
    assert "current_version" not in unauth.json()
    assert "current_revision" not in unauth.json()

    # Invalid token -> 401, no version leaked
    bad_auth = await c["client"].post(
        f"{BASE}/{sid}/proposals",
        json={"proposal_key": str(uuid4()), "expected_version": 0, "request": personnel_body()},
        headers={"Authorization": "Bearer invalid-token"},
    )
    assert bad_auth.status_code == 401
    assert "current_version" not in bad_auth.json()
    assert "current_revision" not in bad_auth.json()

    # Another authenticated user -> 404, no version leaked
    other_user = await post(
        c,
        f"/{sid}/turns",
        {"turn_key": str(uuid4()), "expected_version": 0, "content": "other"},
        "peer",
    )
    assert other_user.status_code == 404
    assert "current_version" not in other_user.json()
    assert "current_revision" not in other_user.json()


@pytest.mark.integration
async def test_integration_concurrent_turns_single_winner_and_409_carries_new_version(closed):
    c = closed
    sid = await new(c)
    ok(
        await post(
            c, f"/{sid}/turns", {"turn_key": str(uuid4()), "expected_version": 0, "content": "v1"}
        )
    )

    r1, r2 = await asyncio.gather(
        post(
            c,
            f"/{sid}/turns",
            {"turn_key": str(uuid4()), "expected_version": 1, "content": "race-a"},
        ),
        post(
            c,
            f"/{sid}/turns",
            {"turn_key": str(uuid4()), "expected_version": 1, "content": "race-b"},
        ),
    )
    statuses = sorted([r1.status_code, r2.status_code])
    assert statuses == [200, 409]
    loser = r1 if r1.status_code == 409 else r2
    loser_body = loser.json()
    assert loser_body["detail"] == "assistant_version_conflict_reload_required"
    assert loser_body["current_version"] == 2
    assert loser_body["current_revision"] is None
    assert loser_body["recovery"]["current_version"] == 2

    view = ok(await c["client"].get(f"{BASE}/{sid}", headers=auth("emp")))
    assert view["version"] == 2
    assert len(view["turns"]) == 2
