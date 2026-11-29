"""Additional P7 adversarial checks with real DB/OPA/provider transactions.

Fault injection changes only supplier failure/clock behavior; no successful
business response, approval, ledger row or receipt is fabricated.
"""

import asyncio
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from apps.mockcorp import procurement as catalog_source
from apps.mockcorp.domain import BusinessError
from apps.mockcorp.service import MockCorp
from psycopg.errors import UniqueViolation

from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401
from tests.test_p7_completion_integration import post
from tests.test_p7_procurement_integration import decide, detail, drive, ledger, quote, submit
from tests.test_p7_procurement_integration import procurement as procurement
from tests.test_p7_repair_integration import approve_and_finish

pytestmark = pytest.mark.integration


async def test_supplier_admission_change_stops_then_requires_fresh_confirmation(
    procurement, monkeypatch
):
    c = procurement
    row = (await submit(c, [("ci-seat", 1)], expected=5500)).json()
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).status_code == 200
    vendor = catalog_source.CATALOG["ci-seat"]["vendor"]
    monkeypatch.setitem(catalog_source.SUPPLIERS, vendor, "suspended")
    assert await drive(c, row["id"]) == "blocked"
    stopped = await detail(c, row["id"])
    assert stopped["waiting_reason"] == "procurement_supplier_qualification_changed"
    state = c["store"].snapshot(c["tenant"])
    assert not state["orders"] and not state["seats"] and state["balance_cents"] == 10000000
    monkeypatch.setitem(catalog_source.SUPPLIERS, vendor, "approved")
    q = (await quote(c, "ci-seat", 1)).json()
    revised = await post(
        c,
        f"/v1/procurement/requests/{row['id']}/revise",
        {
            "text": "准入恢复后重新确认",
            "purpose": "准入恢复后重新确认",
            "expected_total_cents": 5500,
            "lines": [{"item_id": "ci-seat", "quantity": 1, "quote": q["quote"]}],
        },
    )
    assert revised.status_code == 200, revised.text
    await approve_and_finish(c, revised.json())
    assert len(c["store"].snapshot(c["tenant"])["orders"]) == 1


async def test_binding_failure_retains_payment_and_original_resources(procurement, monkeypatch):
    import apps.mockcorp.service as supplier_service

    c = procurement
    row = (await submit(c, [("ci-seat", 1)], expected=5500)).json()
    before = c["store"].snapshot(c["tenant"])
    original = supplier_service.apply

    def failing_binding(state, operation, payload, **kwargs):
        if operation == "money.bind_seat":
            raise BusinessError(409, "injected_binding_failure")
        return original(state, operation, payload, **kwargs)

    monkeypatch.setattr(supplier_service, "apply", failing_binding)
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).status_code == 200
    assert await drive(c, row["id"]) == "blocked"
    current = await detail(c, row["id"])
    assert current["procurement_result"]["status"] == "purchased_unassigned"
    assert current["procurement_result"]["owner_id"] == "emp"
    state = c["store"].snapshot(c["tenant"])
    assert len(state["orders"]) == 1 and not state["seats"] and not state["refunds"]
    assert state["balance_cents"] == 9994500
    assert state["users"] == before["users"] and state["members"] == before["members"]
    assert (await ledger(c))["journal_total_cents"] == state["balance_cents"]
    monkeypatch.setattr(supplier_service, "apply", original)
    oid = next(iter(state["orders"]))
    revision = await post(
        c,
        f"/v1/procurement/requests/{row['id']}/revise",
        {
            "text": "仅交付已购许可",
            "purpose": "仅交付已购许可",
            "expected_total_cents": 0,
            "lines": [
                {
                    "item_id": "ci-seat",
                    "quantity": 1,
                    "reuse_order_id": oid,
                    "assignee_ids": ["emp"],
                }
            ],
        },
    )
    assert revision.status_code == 200, revision.text
    await approve_and_finish(c, revision.json())
    state = c["store"].snapshot(c["tenant"])
    assert len(state["orders"]) == len(state["seats"]) == 1
    assert state["balance_cents"] == 9994500 and not state["refunds"]


async def test_one_human_with_both_roles_cannot_sign_both_gates(procurement):
    c = procurement
    settings = c["holder"][0]
    c["holder"][0] = settings.model_copy(
        update={
            "auth_credentials": [
                i.model_copy(
                    update={
                        "roles": [*i.roles, "finance"],
                        "capabilities": [*i.capabilities, "procurement.approve_high_amount"],
                        "approval_limit_cents": 2000000,
                    }
                )
                if i.user_id == "lead"
                else i
                for i in settings.auth_credentials
            ]
        }
    )
    row = (await submit(c, [("sandbox-seat", 2)], expected=999800)).json()
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).status_code == 200
    assert await drive(c, row["id"]) == "awaiting_approval"
    second = await decide(c, row["id"], row["plan_hash"], "finance", "lead")
    assert second.status_code == 403, second.text
    assert not c["store"].snapshot(c["tenant"])["orders"]
    assert c["store"].snapshot(c["tenant"])["balance_cents"] == 10000000


async def test_cross_tenant_service_credential_cannot_quote_or_read_balance(procurement):
    c = procurement
    settings = c["holder"][0]
    c["holder"][0] = settings.model_copy(
        update={
            "auth_credentials": [
                i.model_copy(update={"tenant": "unrelated-tenant"}) if i.user_id == "service" else i
                for i in settings.auth_credentials
            ]
        }
    )
    c["api"].state.settings = c["holder"][0]
    for response in (
        await quote(c, "ci-seat", 1),
        await c["client"].get("/v1/procurement/account", headers=auth("finance")),
    ):
        assert response.status_code == 403, response.text
        assert response.json()["detail"] == "procurement_supplier_tenant_mismatch"
    assert not c["store"].snapshot(c["tenant"])["orders"]


async def test_concurrent_rule_versions_and_failed_audit_are_atomic(procurement, monkeypatch):
    c = procurement

    async def publish(amount):
        return await c["client"].post(
            "/v1/procurement/threshold",
            headers=auth("finance"),
            json={"threshold_cents": amount, "reason": "并发规则"},
        )

    results = await asyncio.gather(publish(800000), publish(500000))
    assert all(r.status_code == 200 for r in results), [r.text for r in results]
    assert {r.json()["version"] for r in results} == {1, 2}
    async with c["service"].connection() as conn:
        rows = await (
            await conn.execute(
                "SELECT payload FROM audit_events WHERE tenant=%s "
                "AND action='finance.policy.manage'",
                (c["tenant"],),
            )
        ).fetchall()
    assert len(rows) == 2
    original = c["service"].audit.append

    async def fail_audit(*args, **kwargs):
        if len(args) > 3 and args[3] == "finance.policy.manage":
            raise RuntimeError("injected_audit_failure")
        return await original(*args, **kwargs)

    monkeypatch.setattr(c["service"].audit, "append", fail_audit)
    with pytest.raises(RuntimeError, match="injected_audit_failure"):
        await publish(600000)
    async with c["service"].connection() as conn:
        count = await (
            await conn.execute(
                "SELECT count(*) AS n FROM procurement_policy_versions WHERE tenant=%s",
                (c["tenant"],),
            )
        ).fetchone()
    assert count["n"] == 2


async def test_read_only_new_account_has_true_opening_without_fake_order(procurement):
    c = procurement
    tenant = "p7-readonly-" + uuid4().hex
    page = await asyncio.to_thread(c["store"].ledger, tenant)
    assert page["state_balance_cents"] == page["journal_total_cents"] == 10000000
    assert page["entry_count"] == 1 and page["items"][0]["entry_type"] == "opening"
    assert not c["store"].snapshot(tenant)["orders"]
    assert (await asyncio.to_thread(c["store"].ledger, tenant))["entry_count"] == 1


async def test_ledger_unique_conflict_rolls_back_state_order_and_receipt(procurement, monkeypatch):
    c = procurement
    money = MockCorp(c["store"], c["store"].settings)
    q = (await quote(c, "ci-seat", 1)).json()
    key = str(uuid4())
    original = c["store"]._write_ledger

    def conflicting(conn, tenant, business_key, diff):
        original(conn, tenant, business_key, diff)
        # Force the actual unique constraint on the same financial movement.
        original(conn, tenant, business_key, diff)

    monkeypatch.setattr(c["store"], "_write_ledger", conflicting)
    with pytest.raises(UniqueViolation):
        money.execute(
            c["tenant"],
            "money.create_order",
            {
                "item": "ci-seat",
                "quantity": 1,
                "unit_price_cents": 5500,
                "quote": q["quote"],
            },
            key=key,
            actor="test:ledger-conflict",
        )
    state = c["store"].snapshot(c["tenant"])
    assert not state["orders"] and state["balance_cents"] == 10000000
    async with c["service"].connection() as conn:
        assert not await (
            await conn.execute(
                "SELECT key FROM mockcorp_receipts WHERE tenant=%s AND key=%s", (c["tenant"], key)
            )
        ).fetchone()
    assert not [e for e in (await ledger(c))["items"] if e["entry_type"] == "purchase"]


async def test_expired_quote_revision_preserves_old_snapshot(procurement, monkeypatch):
    c = procurement
    row = (await submit(c, [("ci-seat", 1)], expected=5500)).json()
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).status_code == 200
    import core.procurement.runtime as runtime

    original_clock = datetime

    class AfterQuoteExpiry(datetime):
        @classmethod
        def now(cls, tz=None):
            return original_clock.now(tz) + timedelta(minutes=16)

    monkeypatch.setattr(runtime, "datetime", AfterQuoteExpiry)
    assert await drive(c, row["id"]) == "blocked"
    assert not c["store"].snapshot(c["tenant"])["orders"]
    monkeypatch.setattr(runtime, "datetime", original_clock)
    q = (await quote(c, "ci-seat", 1)).json()
    response = await post(
        c,
        f"/v1/procurement/requests/{row['id']}/revise",
        {
            "text": "过期后重新办理",
            "purpose": "过期后重新办理",
            "expected_total_cents": 5500,
            "lines": [{"item_id": "ci-seat", "quantity": 1, "quote": q["quote"]}],
        },
    )
    assert response.status_code == 200, response.text
    await approve_and_finish(c, response.json())
    assert (await detail(c, row["id"]))["snapshot"] == row["snapshot"]
    assert len(c["store"].snapshot(c["tenant"])["orders"]) == 1


async def test_partial_delivery_retries_only_remaining_person_without_second_payment(
    procurement, monkeypatch
):
    import apps.mockcorp.service as supplier_service

    c = procurement
    row = (
        await submit(c, [("ci-seat", 2)], expected=11000, who="hr", assignee_ids=["emp", "peer"])
    ).json()
    original = supplier_service.apply

    def fail_second_person(state, operation, payload, **kwargs):
        if operation == "money.bind_seat" and state["seats"]:
            raise BusinessError(409, "injected_second_binding_failure")
        return original(state, operation, payload, **kwargs)

    monkeypatch.setattr(supplier_service, "apply", fail_second_person)
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).status_code == 200
    assert await drive(c, row["id"]) == "blocked"
    result = (await detail(c, row["id"], "hr"))["procurement_result"]
    assert result["status"] == "partially_delivered" and result["delivered_seats"] == 1
    state = c["store"].snapshot(c["tenant"])
    assert len(state["orders"]) == len(state["seats"]) == 1
    assert state["balance_cents"] == 9989000 and not state["refunds"]
    original_seat = dict(state["seats"])
    monkeypatch.setattr(supplier_service, "apply", original)
    oid = next(iter(state["orders"]))
    revised = await post(
        c,
        f"/v1/procurement/requests/{row['id']}/revise",
        {
            "text": "仅补交第二人席位",
            "purpose": "完成原已购需求",
            "expected_total_cents": 0,
            "lines": [
                {
                    "item_id": "ci-seat",
                    "quantity": 1,
                    "reuse_order_id": oid,
                    "assignee_ids": ["peer"],
                }
            ],
        },
        who="hr",
    )
    assert revised.status_code == 200, revised.text
    await approve_and_finish(c, revised.json(), who="hr")
    state = c["store"].snapshot(c["tenant"])
    assert len(state["orders"]) == 1 and len(state["seats"]) == 2
    assert all(state["seats"][key] == value for key, value in original_seat.items())
    assert state["balance_cents"] == 9989000 and not state["refunds"]
    assert len([e for e in (await ledger(c))["items"] if e["entry_type"] == "purchase"]) == 1
