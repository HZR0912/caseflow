"""P7 procurement over real PostgreSQL, OPA, the worker and the MockCorp supplier.

Prices, balances and journal totals are read back from the supplier. The only
constants asserted are the seeded catalog prices and the documented default
threshold, both of which are supplier/config facts rather than test inventions.
"""

import uuid

import pytest
import pytest_asyncio
from apps.mockcorp import procurement as mock_procurement
from apps.mockcorp.procurement import CATALOG
from apps.mockcorp.service import MockCorp
from core.procurement import policy as threshold_policy
from core.procurement import supplier

from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401

pytestmark = pytest.mark.integration

CI = CATALOG["ci-seat"]["unit_price_cents"]  # 5500
DESIGN = CATALOG["design-seat"]["unit_price_cents"]  # 259900
OBS = CATALOG["observability-seat"]["unit_price_cents"]  # 75000
SANDBOX = CATALOG["sandbox-seat"]["unit_price_cents"]  # 499900


def new_key():
    return str(uuid.uuid4())


@pytest_asyncio.fixture
async def procurement(closed):  # noqa: F811
    """Add the P7 capabilities the contract requires to the isolated identities."""
    c = closed
    settings = c["holder"][0]
    elevated = {
        "finance": ["finance.policy.manage", "inventory.finance"],
        "security": ["inventory.finance", "assets.manage"],
        "admin": ["inventory.finance"],
    }
    credentials = [
        item.model_copy(update={"capabilities": [*item.capabilities, *elevated[item.user_id]]})
        if item.user_id in elevated
        else item
        for item in settings.auth_credentials
    ]
    from pydantic import SecretStr

    c["holder"][0] = settings.model_copy(
        update={
            "auth_credentials": credentials,
            # The isolated tenant's restricted service identity, as in production config.
            "provider_service_identity": SecretStr("service"),
        }
    )
    from apps.api.auth import subject_from_credential

    c["subjects"] = {i.user_id: subject_from_credential(i) for i in credentials}
    c["api"].state.settings = c["holder"][0]
    c["api"].state.supplier_client = c["provider"]
    money = MockCorp(c["store"], c["store"].settings)
    for person in ("emp", "peer", "lead", "hr"):
        user = money.execute(
            c["tenant"],
            "identity.create_user",
            {"display_name": person, "username": "proc_" + person},
            key="p7-user-" + person,
            actor="seed:isolated-test",
        )
        assert user.status == 201, user.body
        identity_id = user.body["result"]["id"]
        for path, payload in (
            (
                "accounts",
                {
                    "system": "money",
                    "external_id": identity_id,
                    "identity_user_id": identity_id,
                    "department_id": "front",
                    "kind": "personnel",
                    "protected": False,
                    "expected_version": 0,
                },
            ),
            (
                "mappings",
                {
                    "system": "money",
                    "external_id": identity_id,
                    "person_id": person,
                    "expected_version": 0,
                },
            ),
        ):
            response = await c["client"].put(
                "/v1/assets/" + path, json=payload, headers=auth("security")
            )
            assert response.status_code == 200, response.text
    yield c


async def catalog(c, who="emp"):
    response = await c["client"].get("/v1/procurement/catalog", headers=auth(who))
    assert response.status_code == 200, response.text
    return {item["item_id"]: item for item in response.json()["items"]}


async def quote(c, item_id, quantity, who="emp"):
    return await c["client"].post(
        "/v1/procurement/quote",
        json={"item_id": item_id, "quantity": quantity},
        headers=auth(who),
    )


async def submit(c, lines, *, who="emp", expected, key_value=None, assignee_ids=None):
    signature = (who, tuple(lines), expected, tuple(assignee_ids or []))
    cache = c.setdefault("confirmed_test_quotes", {})
    if key_value and (key_value, signature) in cache:
        confirmed = cache[(key_value, signature)]
    else:
        confirmed = []
        for item, quantity in lines:
            response = await quote(c, item, quantity, who)
            assert response.status_code == 200, response.text
            confirmed.append(
                {"item_id": item, "quantity": quantity, "quote": response.json()["quote"]}
            )
        if key_value:
            cache[(key_value, signature)] = confirmed
    return await c["client"].post(
        "/v1/procurement/requests",
        json={
            "lines": confirmed,
            "purpose": "研发工具采购",
            "text": "购买研发工具席位",
            "expected_total_cents": expected,
            "assignee_ids": assignee_ids or [],
        },
        headers={**auth(who), "Idempotency-Key": key_value or new_key()},
    )


async def decide(c, request_id, plan_hash, gate, who, reason="同意"):
    return await c["client"].post(
        f"/v1/approval-requests/{request_id}/decision",
        json={
            "decision": "approve",
            "reason": reason,
            "plan_hash": plan_hash,
            "operation_id": new_key(),
            "gate_id": gate,
        },
        headers=auth(who),
    )


async def drive(c, request_id):
    await c["jobs"].run(request_id)
    async with c["service"].connection() as conn:
        row = await (
            await conn.execute("SELECT status FROM approval_requests WHERE id=%s", (request_id,))
        ).fetchone()
        return row["status"]


async def detail(c, request_id, who="emp"):
    response = await c["client"].get(f"/v1/approval-requests/{request_id}", headers=auth(who))
    assert response.status_code == 200, response.text
    return response.json()


async def ledger(c, who="finance", limit=200):
    response = await c["client"].get(
        "/v1/procurement/ledger", params={"limit": limit}, headers=auth(who)
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_catalog_and_quote_come_from_the_supplier(procurement):
    items = await catalog(procurement)
    assert set(items) == set(CATALOG)
    for item_id, item in items.items():
        assert item["unit_price_cents"] == CATALOG[item_id]["unit_price_cents"]
        assert item["currency"] == "CNY"

    response = await quote(procurement, "ci-seat", 3)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["unit_price_cents"] == CI
    assert body["total_cents"] == 3 * CI
    assert body["valid_until"] and body["catalog_version"]
    assert body["quote"].count(".") == 1


async def test_low_amount_freezes_one_gate_and_the_documented_threshold(procurement):
    quantity = 1
    amount = quantity * CI
    response = await submit(procurement, [("ci-seat", quantity)], expected=amount)
    assert response.status_code == 200, response.text
    body = response.json()
    assert [gate["gate_id"] for gate in body["gates"]] == ["procurement"]
    frozen = body["snapshot"]["procurement"]
    assert frozen["total_cents"] == amount
    assert frozen["threshold_cents"] == 500000
    assert frozen["policy_version"] == threshold_policy.DEFAULT_POLICY_VERSION
    assert frozen["high_amount"] is False
    for step in body["snapshot"]["plan"]["steps"]:
        if step["operation"] != "money.create_order":
            continue
        assert step["arguments"]["unit_price_cents"] == CI
        assert step["arguments"]["quote"]

    approved = await decide(
        procurement, body["request_id"], body["plan_hash"], "procurement", "lead"
    )
    assert approved.status_code == 200, approved.text
    assert await drive(procurement, body["request_id"]) == "succeeded"

    purchase = [
        row
        for row in (await ledger(procurement))["items"]
        if row["entry_type"] == "purchase" and row["amount_cents"] == -amount
    ]
    assert len(purchase) == 1
    account = await procurement["client"].get("/v1/procurement/account", headers=auth("finance"))
    assert account.json()["reconciled"] is True


async def test_exact_threshold_is_a_high_amount_purchase(procurement):
    """500000 exactly must not fall into the cheap branch."""
    # design(259900) + 3 x observability(75000) = 484900 is too low; use 4.
    lines = [("design-seat", 1), ("observability-seat", 4)]
    amount = DESIGN + 4 * OBS
    assert amount == 559900
    response = await submit(procurement, lines, expected=amount)
    assert response.status_code == 200, response.text
    assert [g["gate_id"] for g in response.json()["gates"]] == ["procurement", "finance"]

    # Construct the exact boundary through a catalog override that keeps the real
    # supplier validation path, then restore it.
    original = mock_procurement.CATALOG["ci-seat"]["unit_price_cents"]
    try:
        mock_procurement.CATALOG["ci-seat"] = {
            **mock_procurement.CATALOG["ci-seat"],
            "unit_price_cents": 500000,
        }
        exact = await submit(procurement, [("ci-seat", 1)], expected=500000)
        assert exact.status_code == 200, exact.text
        assert [g["gate_id"] for g in exact.json()["gates"]] == ["procurement", "finance"]
        assert exact.json()["snapshot"]["procurement"]["high_amount"] is True
    finally:
        mock_procurement.CATALOG["ci-seat"] = {
            **mock_procurement.CATALOG["ci-seat"],
            "unit_price_cents": original,
        }


async def test_high_amount_needs_two_independent_qualified_approvers(procurement):
    amount = 2 * SANDBOX  # 999800
    response = await submit(
        procurement, [("sandbox-seat", 2)], expected=amount, who="hr", assignee_ids=["emp", "peer"]
    )
    assert response.status_code == 200, response.text
    row = response.json()
    request_id, plan_hash = row["request_id"], row["plan_hash"]

    first = await decide(procurement, request_id, plan_hash, "procurement", "lead", "业务必要")
    assert first.status_code == 200, first.text
    before = procurement["store"].snapshot(procurement["tenant"])
    assert await drive(procurement, request_id) == "awaiting_approval"
    assert (await detail(procurement, request_id, who="hr"))["current_gate"] == "finance"
    after = procurement["store"].snapshot(procurement["tenant"])
    assert after["balance_cents"] == before["balance_cents"]
    assert after["orders"] == before["orders"] == {}
    assert after["seats"] == before["seats"] == {}
    assert not [r for r in (await ledger(procurement))["items"] if r["entry_type"] == "purchase"]

    # Same person, second gate: a new operation id does not make it independent.
    repeat = await decide(procurement, request_id, plan_hash, "finance", "lead")
    assert repeat.status_code == 403, repeat.text

    # Finance role without the high-amount capability / limit is not enough.
    assert (
        await decide(procurement, request_id, plan_hash, "finance", "plain_finance")
    ).status_code == 403
    assert (
        await decide(procurement, request_id, plan_hash, "finance", "limited")
    ).status_code == 403
    # A technical security role cannot approve a purchase.
    assert (
        await decide(procurement, request_id, plan_hash, "finance", "security")
    ).status_code == 403

    second = await decide(procurement, request_id, plan_hash, "finance", "finance", "额度复核")
    assert second.status_code == 200, second.text
    assert await drive(procurement, request_id) == "succeeded"

    rows = [
        r
        for r in (await ledger(procurement))["items"]
        if r["entry_type"] == "purchase" and r["amount_cents"] == -amount
    ]
    assert len(rows) == 1
    final = await detail(procurement, request_id, who="hr")
    assert final["status"] == "succeeded"
    assert final["procurement_result"]["delivered_seats"] == 2


async def test_self_approval_is_refused(procurement):
    amount = 10 * CI
    response = await submit(procurement, [("ci-seat", 10)], who="lead", expected=amount)
    assert response.status_code == 200, response.text
    body = response.json()
    forbidden = await decide(
        procurement, body["request_id"], body["plan_hash"], "procurement", "lead"
    )
    assert forbidden.status_code in {403, 409}, forbidden.text


async def test_employee_cannot_read_the_company_account(procurement):
    assert (
        await procurement["client"].get("/v1/procurement/account", headers=auth("emp"))
    ).status_code == 403
    assert (
        await procurement["client"].get("/v1/procurement/ledger", headers=auth("emp"))
    ).status_code == 403
    allowed = await procurement["client"].get("/v1/procurement/account", headers=auth("finance"))
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["reconciled"] is True
    assert (
        await procurement["client"].get("/v1/procurement/account", headers=auth("security"))
    ).status_code == 403


async def test_threshold_change_routes_new_requests_and_preserves_existing_stricter_gates(
    procurement,
):
    amount = 2 * DESIGN  # 519800: high at 5000, low at 8000
    first = await submit(procurement, [("design-seat", 2)], expected=amount)
    assert first.status_code == 200, first.text
    assert first.json()["snapshot"]["procurement"]["high_amount"] is True

    published = await procurement["client"].post(
        "/v1/procurement/threshold",
        json={"threshold_cents": 800000, "reason": "季度预算调整"},
        headers=auth("finance"),
    )
    assert published.status_code == 200, published.text
    assert published.json()["threshold_cents"] == 800000

    second = await submit(procurement, [("design-seat", 2)], expected=amount)
    assert second.status_code == 200, second.text
    frozen = second.json()["snapshot"]["procurement"]
    assert frozen["high_amount"] is False
    assert frozen["threshold_cents"] == 800000
    assert [g["gate_id"] for g in second.json()["gates"]] == ["procurement"]

    # The in-flight request keeps the rule it was submitted under.
    in_flight = await detail(procurement, first.json()["request_id"])
    assert in_flight["snapshot"]["procurement"]["threshold_cents"] == 500000
    assert [g["gate_id"] for g in in_flight["gates"]] == ["procurement", "finance"]

    restore = await procurement["client"].post(
        "/v1/procurement/threshold",
        json={"threshold_cents": 500000, "reason": "恢复默认"},
        headers=auth("finance"),
    )
    assert restore.status_code == 200
    third = await submit(procurement, [("design-seat", 2)], expected=amount)
    assert third.json()["snapshot"]["procurement"]["threshold_cents"] == 500000
    assert len(third.json()["gates"]) == 2

    history = (
        await procurement["client"].get("/v1/procurement/threshold", headers=auth("emp"))
    ).json()
    versions = [h["threshold_cents"] for h in history["history"]]
    assert versions == [500000, 800000, 500000]


async def test_only_authorized_finance_can_change_the_threshold(procurement):
    for who in ("lead", "emp", "hr", "security", "intern"):
        response = await procurement["client"].post(
            "/v1/procurement/threshold",
            json={"threshold_cents": 100, "reason": "试图放宽"},
            headers=auth(who),
        )
        assert response.status_code == 403, (who, response.text)
    async with procurement["service"].connection() as conn:
        cents, _ = await threshold_policy.current_threshold(conn, procurement["tenant"])
    assert cents == 500000


async def test_submit_rejects_a_total_the_requester_never_saw(procurement):
    response = await submit(procurement, [("ci-seat", 2)], expected=1)
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "procurement_quote_changed_before_submit"


async def test_price_change_after_approval_blocks_execution(procurement):
    """A quote is not a price guarantee: moving the catalog must stop the order."""
    quantity = 2
    amount = quantity * CI
    response = await submit(procurement, [("ci-seat", quantity)], expected=amount)
    assert response.status_code == 200, response.text
    row = response.json()
    approved = await decide(procurement, row["request_id"], row["plan_hash"], "procurement", "lead")
    assert approved.status_code == 200, approved.text

    original = mock_procurement.CATALOG["ci-seat"]["unit_price_cents"]
    try:
        mock_procurement.CATALOG["ci-seat"] = {
            **mock_procurement.CATALOG["ci-seat"],
            "unit_price_cents": original + 100,
        }
        status = await drive(procurement, row["request_id"])
    finally:
        mock_procurement.CATALOG["ci-seat"] = {
            **mock_procurement.CATALOG["ci-seat"],
            "unit_price_cents": original,
        }
    assert status == "blocked"
    state = await detail(procurement, row["request_id"])
    assert "procurement_price_changed_requote_required" in str(state.get("waiting_reason"))
    # Nothing was ordered at the new price.
    matched = [
        r
        for r in (await ledger(procurement))["items"]
        if r["entry_type"] == "purchase" and r["amount_cents"] == -amount
    ]
    assert matched == []


async def test_insufficient_balance_is_a_named_stop(procurement):
    # Leave a known amount using a real fixture order; do not skip an unsuitable balance.
    money = MockCorp(procurement["store"], procurement["store"].settings)
    initial = procurement["store"].snapshot(procurement["tenant"])["balance_cents"]
    drained = money.execute(
        procurement["tenant"],
        "money.create_order",
        {"item": "fixture-prior-purchase", "quantity": 1, "unit_price_cents": initial - 500000},
        key="p7-balance-fixture-" + new_key(),
        actor="seed:isolated-test",
    )
    assert drained.status == 201, drained.body
    # The isolated tenant starts with a large balance; drain it with a real order
    # for more than it holds so the failure is the supplier's own check.
    account = await procurement["client"].get("/v1/procurement/account", headers=auth("finance"))
    balance = account.json()["balance_cents"]
    # Ask for a quote at a quantity the tenant cannot afford.
    original = mock_procurement.CATALOG["sandbox-seat"]["unit_price_cents"]
    try:
        mock_procurement.CATALOG["sandbox-seat"] = {
            **mock_procurement.CATALOG["sandbox-seat"],
            "unit_price_cents": balance + 1,
        }
        response = await submit(procurement, [("sandbox-seat", 1)], expected=balance + 1)
        assert response.status_code == 200, response.text
        row = response.json()
        await decide(procurement, row["request_id"], row["plan_hash"], "procurement", "lead")
        assert await drive(procurement, row["request_id"]) == "awaiting_approval"
        finance = await decide(
            procurement, row["request_id"], row["plan_hash"], "finance", "finance"
        )
        assert finance.status_code == 200, finance.text
        status = await drive(procurement, row["request_id"])
    finally:
        mock_procurement.CATALOG["sandbox-seat"] = {
            **mock_procurement.CATALOG["sandbox-seat"],
            "unit_price_cents": original,
        }
    assert status == "blocked"
    state = await detail(procurement, row["request_id"])
    assert "procurement_insufficient_funds" in str(state.get("waiting_reason"))


async def test_purchase_and_refund_are_two_journal_rows(procurement):
    money = MockCorp(procurement["store"], procurement["store"].settings)
    token = (await quote(procurement, "ci-seat", 2)).json()["quote"]
    order = money.execute(
        procurement["tenant"],
        "money.create_order",
        {"item": "ci-seat", "quantity": 2, "unit_price_cents": CI, "quote": token},
        key="p7-ledger-" + new_key(),
        actor="test:supplier",
    )
    assert order.status == 201, order.body
    order_id = order.body["result"]["id"]
    refund = money.execute(
        procurement["tenant"],
        "money.refund",
        {"order_id": order_id, "amount_cents": 2 * CI},
        key="p7-refund-" + new_key(),
        actor="test:supplier",
    )
    assert refund.status == 201, refund.body

    page = await supplier.ledger(
        procurement["provider"], "http://provider", "Bearer security", limit=200
    )
    rows = [r for r in page.items if r["order_id"] == order_id]
    assert [r["entry_type"] for r in rows] == ["purchase", "refund"]
    assert [r["amount_cents"] for r in rows] == [-2 * CI, 2 * CI]
    assert page.journal_total_cents == page.state_balance_cents


async def test_replaying_a_supplier_key_appends_no_second_entry(procurement):
    money = MockCorp(procurement["store"], procurement["store"].settings)
    token = (await quote(procurement, "ci-seat", 1)).json()["quote"]
    key = "p7-replay-" + new_key()
    payload = {"item": "ci-seat", "quantity": 1, "unit_price_cents": CI, "quote": token}
    for _ in range(2):
        reply = money.execute(
            procurement["tenant"], "money.create_order", payload, key=key, actor="test:supplier"
        )
        assert reply.status == 201, reply.body
    page = await supplier.ledger(
        procurement["provider"], "http://provider", "Bearer security", limit=200
    )
    assert len([r for r in page.items if r["idempotency_key"] == key]) == 1


async def test_a_quote_cannot_be_spent_twice(procurement):
    money = MockCorp(procurement["store"], procurement["store"].settings)
    token = (await quote(procurement, "design-seat", 1)).json()["quote"]
    payload = {"item": "design-seat", "quantity": 1, "unit_price_cents": DESIGN, "quote": token}
    assert (
        money.execute(
            procurement["tenant"],
            "money.create_order",
            payload,
            key="p7-once-a-" + new_key(),
            actor="test:supplier",
        ).status
        == 201
    )
    reuse = money.execute(
        procurement["tenant"],
        "money.create_order",
        payload,
        key="p7-once-b-" + new_key(),
        actor="test:supplier",
    )
    assert reuse.status == 409
    assert reuse.body["error"]["code"] == "quote_already_ordered"


async def test_forged_unit_price_is_refused_by_the_supplier(procurement):
    money = MockCorp(procurement["store"], procurement["store"].settings)
    token = (await quote(procurement, "ci-seat", 2)).json()["quote"]
    forged = money.execute(
        procurement["tenant"],
        "money.create_order",
        {"item": "ci-seat", "quantity": 2, "unit_price_cents": 1, "quote": token},
        key="p7-forged-" + new_key(),
        actor="test:supplier",
    )
    assert forged.status == 409
    assert forged.body["error"]["code"] == "quote_binding_mismatch"


async def test_expired_quote_is_refused(procurement, monkeypatch):
    token = (await quote(procurement, "ci-seat", 1)).json()["quote"]
    import time as clock

    original_time = clock.time
    monkeypatch.setattr(mock_procurement.time, "time", lambda: original_time() + 10_000)
    with pytest.raises(ValueError, match="quote_expired"):
        mock_procurement.verify_quote(
            procurement["holder"][0].provider_grant_secret.get_secret_value(),
            token,
            procurement["tenant"],
        )


async def test_quote_is_bound_to_its_tenant(procurement):
    token = (await quote(procurement, "ci-seat", 1)).json()["quote"]
    with pytest.raises(ValueError, match="quote_tenant_mismatch"):
        mock_procurement.verify_quote(
            procurement["holder"][0].provider_grant_secret.get_secret_value(),
            token,
            "another-tenant",
        )
