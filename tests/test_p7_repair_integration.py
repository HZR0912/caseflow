"""P7 repair acceptance; real database, OPA, worker and synthetic supplier state."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from apps.mockcorp import procurement as catalog_source
from apps.mockcorp.service import MockCorp
from core.procurement import policy

from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401
from tests.test_p7_procurement_integration import (
    decide,
    detail,
    drive,
    ledger,
    new_key,
    quote,
    submit,
)
from tests.test_p7_procurement_integration import procurement as procurement

pytestmark = pytest.mark.integration


async def approve_and_finish(c, row, *, who="emp"):
    first = await decide(c, row["id"], row["plan_hash"], "procurement", "lead")
    assert first.status_code == 200, first.text
    state = await drive(c, row["id"])
    if len(row["gates"]) > 1:
        assert state == "awaiting_approval"
        assert c["store"].snapshot(c["tenant"])["orders"] == {}
        second = await decide(c, row["id"], row["plan_hash"], "finance", "finance")
        assert second.status_code == 200, second.text
        state = await drive(c, row["id"])
    assert state == "succeeded", await detail(c, row["id"], who)


@pytest.mark.parametrize(
    "cents,gate_ids",
    [
        (499999, ["procurement"]),
        (500000, ["procurement", "finance"]),
        (500001, ["procurement", "finance"]),
    ],
)
async def test_exact_boundaries_pay_and_deliver_once(procurement, monkeypatch, cents, gate_ids):
    c = procurement
    monkeypatch.setitem(
        catalog_source.CATALOG,
        "ci-seat",
        {**catalog_source.CATALOG["ci-seat"], "unit_price_cents": cents},
    )
    response = await submit(c, [("ci-seat", 1)], expected=cents)
    assert response.status_code == 200, response.text
    row = response.json()
    assert [g["gate_id"] for g in row["gates"]] == gate_ids
    await approve_and_finish(c, row)
    assert await drive(c, row["id"]) == "succeeded"
    state = c["store"].snapshot(c["tenant"])
    assert len(state["orders"]) == len(state["seats"]) == 1
    assert state["balance_cents"] == 10000000 - cents
    assert len([r for r in (await ledger(c))["items"] if r["entry_type"] == "purchase"]) == 1
    assert (await detail(c, row["id"]))["procurement_result"]["status"] == "delivered"


async def publish(c, cents):
    response = await c["client"].post(
        "/v1/procurement/threshold",
        json={"threshold_cents": cents, "reason": "隔离验收规则"},
        headers=auth("finance"),
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_tightening_appends_finance_and_blocks_old_payment_authority(
    procurement, monkeypatch
):
    c = procurement
    await publish(c, 800000)
    monkeypatch.setitem(
        catalog_source.CATALOG,
        "ci-seat",
        {**catalog_source.CATALOG["ci-seat"], "unit_price_cents": 700000},
    )
    row = (await submit(c, [("ci-seat", 1)], expected=700000)).json()
    assert len(row["gates"]) == 1
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).status_code == 200
    restored = await publish(c, 500000)
    assert await drive(c, row["id"]) == "awaiting_approval"
    state = c["store"].snapshot(c["tenant"])
    assert state["balance_cents"] == 10000000 and state["orders"] == state["seats"] == {}
    current = await detail(c, row["id"])
    assert current["current_gate"] == "finance"
    assert current["snapshot"]["procurement"]["threshold_cents"] == 800000
    assert current["plan_hash"] == row["plan_hash"]
    assert any(
        r["policy_version"] == restored["policy_version"]
        for r in current["procurement_rule_checks"]
    )
    assert (await decide(c, row["id"], row["plan_hash"], "finance", "finance")).status_code == 200
    assert await drive(c, row["id"]) == "succeeded"
    assert c["store"].snapshot(c["tenant"])["balance_cents"] == 9300000


async def test_relaxing_never_skips_an_existing_finance_gate(procurement, monkeypatch):
    c = procurement
    monkeypatch.setitem(
        catalog_source.CATALOG,
        "ci-seat",
        {**catalog_source.CATALOG["ci-seat"], "unit_price_cents": 700000},
    )
    row = (await submit(c, [("ci-seat", 1)], expected=700000)).json()
    await publish(c, 800000)
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).status_code == 200
    assert await drive(c, row["id"]) == "awaiting_approval"
    assert (await detail(c, row["id"]))["current_gate"] == "finance"
    assert c["store"].snapshot(c["tenant"])["orders"] == {}


async def test_default_identity_and_future_publication_are_unambiguous(procurement):
    c = procurement
    first = await publish(c, 800000)
    assert first["policy_version"] != policy.DEFAULT_POLICY_VERSION
    future = datetime.now(UTC) + timedelta(days=1)
    scheduled = await c["client"].post(
        "/v1/procurement/threshold",
        json={
            "threshold_cents": 600000,
            "reason": "明日生效",
            "effective_from": future.isoformat(),
        },
        headers=auth("finance"),
    )
    assert scheduled.status_code == 200, scheduled.text
    async with c["service"].connection() as conn:
        assert await policy.current_threshold(conn, c["tenant"]) == (
            800000,
            first["policy_version"],
        )
        assert (
            await policy.current_threshold(conn, c["tenant"], now=future + timedelta(seconds=1))
        )[0] == 600000
    past = await c["client"].post(
        "/v1/procurement/threshold",
        json={
            "threshold_cents": 1,
            "reason": "不合法追溯",
            "effective_from": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
        },
        headers=auth("finance"),
    )
    assert past.status_code == 422


async def test_same_second_independent_quotes_and_orders_do_not_collide(procurement, monkeypatch):
    c = procurement
    now = catalog_source.time.time()
    monkeypatch.setattr(catalog_source.time, "time", lambda: now)
    a = (await quote(c, "ci-seat", 1)).json()
    b = (await quote(c, "ci-seat", 1)).json()
    assert (
        a["expires_at"] == b["expires_at"]
        and a["quote_id"] != b["quote_id"]
        and a["quote"] != b["quote"]
    )
    money = MockCorp(c["store"], c["store"].settings)
    for q in (a, b):
        result = money.execute(
            c["tenant"],
            "money.create_order",
            {
                "item": "ci-seat",
                "quantity": 1,
                "unit_price_cents": q["unit_price_cents"],
                "quote": q["quote"],
            },
            key=new_key(),
            actor="test:supplier",
        )
        assert result.status == 201, result.body
    assert len(c["store"].snapshot(c["tenant"])["orders"]) == 2


async def test_concurrent_purchases_cannot_oversell_stock(procurement):
    c = procurement
    money = MockCorp(c["store"], c["store"].settings)
    quotes = [(await quote(c, "sandbox-seat", 3)).json() for _ in range(2)]

    def buy(q):
        return money.execute(
            c["tenant"],
            "money.create_order",
            {
                "item": "sandbox-seat",
                "quantity": 3,
                "unit_price_cents": q["unit_price_cents"],
                "quote": q["quote"],
            },
            key=new_key(),
            actor="test:concurrent-supplier",
        )

    replies = await asyncio.gather(*(asyncio.to_thread(buy, q) for q in quotes))
    assert sorted(r.status for r in replies) == [201, 409]
    assert (
        next(r for r in replies if r.status == 409).body["error"]["code"]
        == "purchasable_inventory_insufficient"
    )
    state = c["store"].snapshot(c["tenant"])
    assert sum(o["quantity"] for o in state["orders"].values()) == 3
    assert state["balance_cents"] == 10000000 - 3 * 499900


async def test_concurrent_orders_preserve_nonnegative_balance_and_ledger(procurement, monkeypatch):
    c = procurement
    monkeypatch.setitem(
        catalog_source.CATALOG,
        "ci-seat",
        {**catalog_source.CATALOG["ci-seat"], "unit_price_cents": 6000000},
    )
    money = MockCorp(c["store"], c["store"].settings)
    quotes = [(await quote(c, "ci-seat", 1)).json() for _ in range(2)]

    def buy(q):
        return money.execute(
            c["tenant"],
            "money.create_order",
            {"item": "ci-seat", "quantity": 1, "unit_price_cents": 6000000, "quote": q["quote"]},
            key=new_key(),
            actor="test:concurrent-supplier",
        )

    replies = await asyncio.gather(*(asyncio.to_thread(buy, q) for q in quotes))
    assert sorted(r.status for r in replies) == [201, 409]
    assert c["store"].snapshot(c["tenant"])["balance_cents"] == 4000000
    page = await ledger(c)
    assert page["journal_total_cents"] == page["state_balance_cents"] == 4000000


async def test_self_use_is_valid_but_cross_department_or_peer_assignment_is_not(procurement):
    c = procurement
    good = await submit(c, [("ci-seat", 1)], expected=5500, assignee_ids=["emp"])
    assert good.status_code == 200, good.text
    for target in ("peer", "back_emp"):
        bad = await submit(c, [("ci-seat", 1)], expected=5500, assignee_ids=[target])
        assert bad.status_code == 403, bad.text


async def test_multiline_checks_only_the_remaining_payable_balance(procurement):
    c = procurement
    money = MockCorp(c["store"], c["store"].settings)
    seed = money.execute(
        c["tenant"],
        "money.create_order",
        {"item": "fixture-prior-purchase", "quantity": 1, "unit_price_cents": 9900000},
        key=new_key(),
        actor="seed:isolated-test",
    )
    assert seed.status == 201
    response = await submit(c, [("ci-seat", 1), ("observability-seat", 1)], expected=80500)
    assert response.status_code == 200, response.text
    row = response.json()
    await approve_and_finish(c, row)
    assert c["store"].snapshot(c["tenant"])["balance_cents"] == 19500
    assert (await detail(c, row["id"]))["procurement_result"]["delivered_seats"] == 2


async def test_refund_partial_replay_and_overrefund_are_atomic(procurement):
    c = procurement
    money = MockCorp(c["store"], c["store"].settings)
    q = (await quote(c, "ci-seat", 1)).json()
    order = money.execute(
        c["tenant"],
        "money.create_order",
        {"item": "ci-seat", "quantity": 1, "unit_price_cents": 5500, "quote": q["quote"]},
        key=new_key(),
        actor="test:supplier",
    )
    assert order.status == 201
    oid = order.body["result"]["id"]
    key = new_key()
    for _ in range(2):
        refund = money.execute(
            c["tenant"],
            "money.refund",
            {"order_id": oid, "amount_cents": 2000},
            key=key,
            actor="test:supplier",
        )
        assert refund.status == 201, refund.body
    excess = money.execute(
        c["tenant"],
        "money.refund",
        {"order_id": oid, "amount_cents": 4000},
        key=new_key(),
        actor="test:supplier",
    )
    assert excess.status == 409
    page = await ledger(c)
    assert len([r for r in page["items"] if r["entry_type"] == "refund"]) == 1
    assert page["state_balance_cents"] == page["journal_total_cents"] == 9996500


async def test_ledger_pagination_is_stable_and_mutation_is_rejected(procurement):
    c = procurement
    await submit(c, [("ci-seat", 1)], expected=5500)
    page = await ledger(c, limit=1)
    assert page["entry_count"] >= 1
    async with c["service"].connection() as conn:
        with pytest.raises(Exception, match="append_only_financial_record"):
            async with conn.transaction():
                await conn.execute(
                    "UPDATE mockcorp_ledger SET amount_cents=0 WHERE tenant=%s", (c["tenant"],)
                )
    assert (await ledger(c))["journal_total_cents"] == page["journal_total_cents"]
