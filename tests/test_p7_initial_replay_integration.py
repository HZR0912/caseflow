"""Initial P7 retries preserve confirmed input across server-default date changes."""

import asyncio
import hashlib
import json
from datetime import date, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from apps.api.settings import AuthCredential
from apps.mockcorp import procurement as mock_procurement
from core.graph.approval_service import ApprovalService
from core.graph.requests import date as request_date

from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401
from tests.test_p7_procurement_integration import decide, drive, ledger, quote
from tests.test_p7_procurement_integration import procurement as procurement
from tests.test_p7_repair_integration import approve_and_finish

pytestmark = pytest.mark.integration


def pin_default_date(monkeypatch, target: date):
    class PinnedDate(request_date):
        @classmethod
        def today(cls):
            return target

    monkeypatch.setattr("core.graph.requests.date", PinnedDate)


async def quoted_body(c, *, item_id="ci-seat", quantity=1, purpose="跨日恢复原采购"):
    result = await quote(c, item_id, quantity)
    assert result.status_code == 200, result.text
    q = result.json()
    return {
        "text": "软件采购",
        "purpose": purpose,
        "department_id": "front",
        "expected_total_cents": q["total_cents"],
        "lines": [
            {
                "item_id": item_id,
                "quantity": quantity,
                "quote": q["quote"],
                "assignee_ids": [],
            }
        ],
    }


async def post_raw(c, raw: bytes, key: str):
    return await c["client"].post(
        "/v1/procurement/requests",
        content=raw,
        headers={**auth("emp"), "Content-Type": "application/json", "Idempotency-Key": key},
    )


async def request_facts(c, request_id):
    async with c["service"].connection() as conn:
        row = await (
            await conn.execute(
                "SELECT input_hash,replay_hash_version,replay_hash,plan_hash,snapshot "
                "FROM approval_requests WHERE id=%s",
                (request_id,),
            )
        ).fetchone()
        count = await (
            await conn.execute(
                "SELECT count(*) AS n FROM approval_requests WHERE tenant=%s",
                (c["tenant"],),
            )
        ).fetchone()
        gates = await (
            await conn.execute(
                "SELECT gate_id,status,decision,contract_digest,revoked_at "
                "FROM approval_gates WHERE request_id=%s ORDER BY ordinal",
                (request_id,),
            )
        ).fetchall()
        execution = await (
            await conn.execute(
                "SELECT journal FROM execution_runs WHERE request_id=%s", (request_id,)
            )
        ).fetchone()
        receipts = await (
            await conn.execute(
                "SELECT key,fingerprint,status_code,response FROM mockcorp_receipts "
                "WHERE tenant=%s ORDER BY key",
                (c["tenant"],),
            )
        ).fetchall()
    supplier = c["store"].snapshot(c["tenant"])
    journal = await ledger(c)
    return (
        row,
        count["n"],
        supplier,
        journal["journal_total_cents"],
        gates,
        execution,
        receipts,
    )


@pytest.mark.parametrize(
    ("first_day", "retry_day"),
    [
        (date(2026, 10, 31), date(2026, 11, 1)),
        (date(2026, 11, 30), date(2026, 12, 1)),
        (date(2026, 12, 31), date(2027, 1, 1)),
    ],
)
async def test_http_same_raw_body_recovers_across_calendar_boundaries(
    procurement, monkeypatch, first_day, retry_day
):
    c = procurement
    body = await quoted_body(c)
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    assert b'"today"' not in raw
    key = str(uuid4())

    pin_default_date(monkeypatch, first_day)
    first = await post_raw(c, raw, key)
    assert first.status_code == 200, first.text
    original = first.json()
    assert original["status"] == "awaiting_approval"
    same_day = await post_raw(c, raw, key)
    assert same_day.status_code == 200, same_day.text
    assert same_day.json()["id"] == original["id"]

    pin_default_date(monkeypatch, retry_day)
    # Reprice the trusted supplier catalog. A replay must not resolve a new quote.
    old_item = mock_procurement.CATALOG["ci-seat"]
    try:
        mock_procurement.CATALOG["ci-seat"] = {
            **old_item,
            "unit_price_cents": old_item["unit_price_cents"] + 100,
        }
        real_time = __import__("time").time
        monkeypatch.setattr(
            mock_procurement,
            "time",
            SimpleNamespace(time=lambda: real_time() + 3600),
        )
        replay = await post_raw(c, raw, key)
    finally:
        mock_procurement.CATALOG["ci-seat"] = old_item

    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == original["id"]
    assert replay.json()["plan_hash"] == original["plan_hash"]
    assert replay.json()["status"] == "awaiting_approval"
    row, count, supplier, journal_total, *_ = await request_facts(c, original["id"])
    assert count == 1
    assert row["replay_hash_version"] == 1 and len(row["replay_hash"]) == 64
    assert row["plan_hash"] == original["plan_hash"]
    assert len(supplier["orders"]) == len(supplier["seats"]) == 0
    assert supplier["balance_cents"] == journal_total == 10_000_000


async def test_http_explicit_date_remains_bound_to_confirmation(procurement, monkeypatch):
    c = procurement
    first_day = date(2026, 11, 1)
    pin_default_date(monkeypatch, first_day)
    body = await quoted_body(c)
    body["today"] = first_day.isoformat()
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    key = str(uuid4())
    first = await post_raw(c, raw, key)
    assert first.status_code == 200, first.text
    before = await request_facts(c, first.json()["id"])

    changed = {**body, "today": (first_day + timedelta(days=1)).isoformat()}
    replay = await post_raw(
        c, json.dumps(changed, ensure_ascii=False, separators=(",", ":")).encode(), key
    )
    assert replay.status_code == 409, replay.text
    assert replay.json()["detail"] == "creation_key_payload_mismatch"
    after = await request_facts(c, first.json()["id"])
    assert after[1:] == before[1:]


async def test_http_cross_day_same_key_concurrent_retries_create_one_request(
    procurement, monkeypatch
):
    c = procurement
    pin_default_date(monkeypatch, date(2026, 12, 31))
    body = await quoted_body(c)
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    key = str(uuid4())
    original = await post_raw(c, raw, key)
    assert original.status_code == 200, original.text
    pin_default_date(monkeypatch, date(2027, 1, 1))
    first, second = await asyncio.gather(post_raw(c, raw, key), post_raw(c, raw, key))
    assert first.status_code == second.status_code == 200, (first.text, second.text)
    assert first.json()["id"] == second.json()["id"] == original.json()["id"]
    assert first.json()["plan_hash"] == second.json()["plan_hash"] == original.json()["plan_hash"]
    row, count, supplier, journal_total, *_ = await request_facts(c, original.json()["id"])
    assert count == 1 and row["plan_hash"] == first.json()["plan_hash"]
    assert len(supplier["orders"]) == len(supplier["seats"]) == 0
    assert supplier["balance_cents"] == journal_total == 10_000_000


async def test_http_replay_after_approval_before_worker_execution(procurement, monkeypatch):
    c = procurement
    pin_default_date(monkeypatch, date(2026, 11, 1))
    body = await quoted_body(c)
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    key = str(uuid4())
    first = await post_raw(c, raw, key)
    assert first.status_code == 200, first.text
    original = first.json()
    decision = await decide(c, original["id"], original["plan_hash"], "procurement", "lead")
    assert decision.status_code == 200, decision.text
    assert decision.json()["status"] == "queued"
    before = await request_facts(c, original["id"])
    assert before[0]["plan_hash"] == original["plan_hash"]
    assert before[2]["orders"] == before[2]["seats"] == {}

    pin_default_date(monkeypatch, date(2026, 11, 2))
    replay = await post_raw(c, raw, key)
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == original["id"]
    assert replay.json()["plan_hash"] == original["plan_hash"]
    assert replay.json()["status"] == "queued"
    after = await request_facts(c, original["id"])
    assert after[1:] == before[1:]


async def test_http_cross_day_replay_returns_succeeded_without_second_effect(
    procurement, monkeypatch
):
    c = procurement
    pin_default_date(monkeypatch, date(2026, 11, 1))
    body = await quoted_body(c)
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    key = str(uuid4())
    first = await post_raw(c, raw, key)
    assert first.status_code == 200, first.text
    original = first.json()
    await approve_and_finish(c, original)
    before = await request_facts(c, original["id"])

    pin_default_date(monkeypatch, date(2026, 11, 2))
    replay = await post_raw(c, raw, key)
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == original["id"]
    assert replay.json()["status"] == "succeeded"
    after = await request_facts(c, original["id"])
    assert after[0]["plan_hash"] == before[0]["plan_hash"]
    assert after[1] == before[1] == 1
    assert len(after[2]["orders"]) == len(before[2]["orders"]) == 1
    assert len(after[2]["seats"]) == len(before[2]["seats"]) == 1
    assert after[2]["balance_cents"] == before[2]["balance_cents"] == 9_994_500
    assert after[3] == before[3] == 9_994_500


async def test_http_replay_preserves_cancelled_state(procurement, monkeypatch):
    c = procurement
    pin_default_date(monkeypatch, date(2026, 11, 1))
    body = await quoted_body(c)
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    key = str(uuid4())
    first = await post_raw(c, raw, key)
    assert first.status_code == 200, first.text
    request_id = first.json()["id"]
    cancel = await c["client"].post(
        f"/v1/approval-requests/{request_id}/cancel", headers=auth("emp")
    )
    assert cancel.status_code == 200, cancel.text
    assert cancel.json()["status"] == "cancelled"
    before = await request_facts(c, request_id)

    pin_default_date(monkeypatch, date(2026, 11, 2))
    replay = await post_raw(c, raw, key)
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == request_id and replay.json()["status"] == "cancelled"
    after = await request_facts(c, request_id)
    assert after[0]["plan_hash"] == before[0]["plan_hash"]
    assert after[1:] == before[1:]


async def test_http_replay_preserves_expired_state(procurement, monkeypatch):
    c = procurement
    pin_default_date(monkeypatch, date(2026, 11, 1))
    body = await quoted_body(c)
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    key = str(uuid4())
    ttl = c["service"].ttl_hours
    c["service"].ttl_hours = -1
    try:
        first = await post_raw(c, raw, key)
    finally:
        c["service"].ttl_hours = ttl
    assert first.status_code == 200, first.text
    request_id = first.json()["id"]
    await c["jobs"].run(request_id)
    expired = await c["client"].get(f"/v1/approval-requests/{request_id}", headers=auth("emp"))
    assert expired.status_code == 200 and expired.json()["status"] == "expired"
    before = await request_facts(c, request_id)

    pin_default_date(monkeypatch, date(2026, 11, 2))
    replay = await post_raw(c, raw, key)
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == request_id and replay.json()["status"] == "expired"
    after = await request_facts(c, request_id)
    assert after[0]["plan_hash"] == before[0]["plan_hash"]
    assert after[1:] == before[1:]


async def test_http_replay_preserves_blocked_state_without_requote(procurement, monkeypatch):
    c = procurement
    pin_default_date(monkeypatch, date(2026, 11, 1))
    body = await quoted_body(c)
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    key = str(uuid4())
    first = await post_raw(c, raw, key)
    assert first.status_code == 200, first.text
    original = first.json()
    assert (
        await decide(c, original["id"], original["plan_hash"], "procurement", "lead")
    ).status_code == 200
    real_time = __import__("time").time
    monkeypatch.setattr(
        mock_procurement,
        "time",
        SimpleNamespace(time=lambda: real_time() + 3600),
    )
    await c["jobs"].run(original["id"])
    blocked = await c["client"].get(f"/v1/approval-requests/{original['id']}", headers=auth("emp"))
    assert blocked.status_code == 200 and blocked.json()["status"] == "blocked"
    before = await request_facts(c, original["id"])

    pin_default_date(monkeypatch, date(2026, 11, 2))
    replay = await post_raw(c, raw, key)
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == original["id"] and replay.json()["status"] == "blocked"
    after = await request_facts(c, original["id"])
    assert after[0]["plan_hash"] == original["plan_hash"]
    assert after[1:] == before[1:]


async def test_http_replay_after_supervisor_gate_retains_finance_gate(procurement, monkeypatch):
    c = procurement
    pin_default_date(monkeypatch, date(2026, 11, 1))
    body = await quoted_body(c, item_id="design-seat", quantity=2)
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    key = str(uuid4())
    first = await post_raw(c, raw, key)
    assert first.status_code == 200, first.text
    original = first.json()
    assert original["gates"][1]["gate_id"] == "finance"
    assert (
        await decide(c, original["id"], original["plan_hash"], "procurement", "lead")
    ).status_code == 200
    assert await drive(c, original["id"]) == "awaiting_approval"
    before_detail = await c["client"].get(
        f"/v1/approval-requests/{original['id']}", headers=auth("emp")
    )
    assert before_detail.json()["current_gate"] == "finance"
    assert before_detail.json()["gates"][0]["decision"]["actor"] == "lead"
    before = await request_facts(c, original["id"])

    pin_default_date(monkeypatch, date(2026, 11, 2))
    replay = await post_raw(c, raw, key)
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == original["id"]
    assert replay.json()["current_gate"] == "finance"
    after = await request_facts(c, original["id"])
    assert after[0]["plan_hash"] == before[0]["plan_hash"]
    assert after[1:] == before[1:]


async def test_legacy_full_hash_replays_only_exact_default_date(procurement, monkeypatch):
    c = procurement
    original_day = date(2026, 11, 1)
    pin_default_date(monkeypatch, original_day)
    body = await quoted_body(c)
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    key = str(uuid4())
    first = await post_raw(c, raw, key)
    assert first.status_code == 200, first.text
    request_id = first.json()["id"]
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE approval_requests SET replay_hash_version=NULL,replay_hash=NULL WHERE id=%s",
            (request_id,),
        )
    same_day = await post_raw(c, raw, key)
    assert same_day.status_code == 200 and same_day.json()["id"] == request_id
    before = await request_facts(c, request_id)

    pin_default_date(monkeypatch, date(2026, 11, 2))
    ambiguous_legacy_replay = await post_raw(c, raw, key)
    assert ambiguous_legacy_replay.status_code == 409
    assert ambiguous_legacy_replay.json()["detail"] == "creation_key_payload_mismatch"
    after = await request_facts(c, request_id)
    assert after[1:] == before[1:]


async def test_http_replay_refuses_after_requester_membership_revoked(procurement, monkeypatch):
    c = procurement
    pin_default_date(monkeypatch, date(2026, 11, 1))
    body = await quoted_body(c)
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    key = str(uuid4())
    first = await post_raw(c, raw, key)
    assert first.status_code == 200, first.text
    request_id = first.json()["id"]
    before = await request_facts(c, request_id)
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE org_members SET active=false WHERE tenant=%s AND id='emp'",
            (c["tenant"],),
        )
    pin_default_date(monkeypatch, date(2026, 11, 2))
    replay = await post_raw(c, raw, key)
    assert replay.status_code == 403
    assert replay.json()["detail"] == "subject_inactive"
    after = await request_facts(c, request_id)
    assert after[1:] == before[1:]


async def test_http_replay_refuses_after_requester_credential_revoked(procurement, monkeypatch):
    c = procurement
    pin_default_date(monkeypatch, date(2026, 11, 1))
    body = await quoted_body(c)
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    key = str(uuid4())
    first = await post_raw(c, raw, key)
    assert first.status_code == 200, first.text
    request_id = first.json()["id"]
    before = await request_facts(c, request_id)

    settings = c["holder"][0].model_copy(
        update={
            "auth_credentials": [
                item.model_copy(update={"active": False}) if item.user_id == "emp" else item
                for item in c["holder"][0].auth_credentials
            ]
        }
    )
    c["holder"][0] = settings
    c["api"].state.settings = settings
    pin_default_date(monkeypatch, date(2026, 11, 2))
    replay = await post_raw(c, raw, key)
    assert replay.status_code == 403
    assert replay.json()["detail"] == "subject_inactive"
    after = await request_facts(c, request_id)
    assert after[1:] == before[1:]


@pytest.mark.parametrize("field", ["purpose", "item", "quantity", "quote", "department", "amount"])
async def test_http_same_key_changed_confirmation_conflicts_without_side_effects(
    procurement, monkeypatch, field
):
    c = procurement
    pin_default_date(monkeypatch, date(2026, 11, 1))
    body = await quoted_body(c)
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    key = str(uuid4())
    first = await post_raw(c, raw, key)
    assert first.status_code == 200, first.text
    request_id = first.json()["id"]
    before = await request_facts(c, request_id)
    changed = json.loads(raw)
    if field == "purpose":
        changed["purpose"] += " changed"
    elif field == "item":
        changed["lines"][0]["item_id"] = "design-seat"
    elif field == "quantity":
        changed["lines"][0]["quantity"] = 2
    elif field == "quote":
        changed["lines"][0]["quote"] += "x"
    elif field == "department":
        changed["department_id"] = "back"
    else:
        changed["expected_total_cents"] += 1
    replay = await post_raw(
        c, json.dumps(changed, ensure_ascii=False, separators=(",", ":")).encode(), key
    )
    assert replay.status_code == 409
    assert replay.json()["detail"] == "creation_key_payload_mismatch"
    after = await request_facts(c, request_id)
    assert after[1:] == before[1:]


async def test_http_replay_after_approval_service_restart(procurement, monkeypatch):
    c = procurement
    pin_default_date(monkeypatch, date(2026, 11, 1))
    body = await quoted_body(c)
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    key = str(uuid4())
    first = await post_raw(c, raw, key)
    assert first.status_code == 200, first.text
    original = first.json()
    before = await request_facts(c, original["id"])
    old = c["service"]
    restarted = ApprovalService(
        old.url,
        c["policy"],
        old.ttl_hours,
        cipher=old.cipher,
        pool=old.pool,
        approvers_provider=old.approvers_provider,
        settings_provider=old.settings_provider,
    )
    c["api"].state.approvals = restarted

    pin_default_date(monkeypatch, date(2027, 1, 1))
    replay = await post_raw(c, raw, key)
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == original["id"]
    assert replay.json()["plan_hash"] == original["plan_hash"]
    after = await request_facts(c, original["id"])
    assert after[1:] == before[1:]


async def test_http_same_key_from_other_tenant_cannot_read_or_reuse_request(
    procurement, monkeypatch
):
    c = procurement
    pin_default_date(monkeypatch, date(2026, 11, 1))
    body = await quoted_body(c)
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    key = str(uuid4())
    first = await post_raw(c, raw, key)
    assert first.status_code == 200, first.text
    request_id = first.json()["id"]
    before = await request_facts(c, request_id)

    token = "p7-replay-other-tenant"
    other_identity = AuthCredential(
        token_sha256=hashlib.sha256(token.encode()).hexdigest(),
        user_id="emp",
        role="employee",
        tenant="other-tenant",
        department_id="front",
    )
    settings = c["holder"][0].model_copy(
        update={"auth_credentials": [*c["holder"][0].auth_credentials, other_identity]}
    )
    c["holder"][0] = settings
    c["api"].state.settings = settings
    response = await c["client"].post(
        "/v1/procurement/requests",
        content=raw,
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "Idempotency-Key": key,
        },
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "procurement_supplier_tenant_mismatch"
    after = await request_facts(c, request_id)
    assert after[1:] == before[1:]
