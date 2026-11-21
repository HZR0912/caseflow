"""Business-path acceptance of P7 recovery, delivery, refund and paid P5."""

from uuid import uuid4

import pytest
from apps.mockcorp import procurement as catalog_source

from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401
from tests.test_p5_onboarding_integration import business_today, prepare_person, prepare_template
from tests.test_p7_procurement_integration import decide, detail, drive, ledger, quote, submit
from tests.test_p7_procurement_integration import procurement as procurement
from tests.test_p7_repair_integration import approve_and_finish

pytestmark = pytest.mark.integration


async def test_people_directory_uses_current_mapped_scope(procurement):
    c = procurement
    own = await c["client"].get("/v1/procurement/people", headers=auth("emp"))
    assert own.status_code == 200, own.text
    assert own.json() == {
        "items": [{"id": "emp", "department_id": "front"}],
        "department_id": "front",
    }
    managed = await c["client"].get("/v1/procurement/people", headers=auth("hr"))
    assert managed.status_code == 200, managed.text
    assert {p["id"] for p in managed.json()["items"]} == {"emp", "peer", "hr", "lead"}


async def post(c, path, body, who="emp", key=None):
    return await c["client"].post(
        path, json=body, headers={**auth(who), "Idempotency-Key": key or str(uuid4())}
    )


async def test_confirmation_binds_exact_quote_not_only_total(procurement):
    c = procurement
    q = (await quote(c, "ci-seat", 1)).json()
    body = {
        "text": "采购",
        "purpose": "开发",
        "expected_total_cents": 5500,
        "lines": [{"item_id": "ci-seat", "quantity": 1}],
    }
    assert (await post(c, "/v1/procurement/requests", body)).status_code == 409
    for token, item, quantity in [
        (q["quote"] + "x", "ci-seat", 1),
        (q["quote"], "design-seat", 1),
        (q["quote"], "ci-seat", 2),
    ]:
        bad = await post(
            c,
            "/v1/procurement/requests",
            {**body, "lines": [{"item_id": item, "quantity": quantity, "quote": token}]},
        )
        assert bad.status_code in {403, 409}, bad.text
    assert not c["store"].snapshot(c["tenant"])["orders"]


async def test_price_change_revises_original_without_mutating_history(procurement, monkeypatch):
    c = procurement
    row = (await submit(c, [("ci-seat", 1)], expected=5500)).json()
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).status_code == 200
    monkeypatch.setitem(
        catalog_source.CATALOG,
        "ci-seat",
        {**catalog_source.CATALOG["ci-seat"], "unit_price_cents": 5600},
    )
    assert await drive(c, row["id"]) == "blocked"
    assert not c["store"].snapshot(c["tenant"])["orders"]
    q = (await quote(c, "ci-seat", 1)).json()
    revised = await post(
        c,
        f"/v1/procurement/requests/{row['id']}/revise",
        {
            "text": "重新确认",
            "purpose": "开发",
            "expected_total_cents": 5600,
            "lines": [{"item_id": "ci-seat", "quantity": 1, "quote": q["quote"]}],
        },
    )
    assert revised.status_code == 200, revised.text
    new = revised.json()
    assert new["id"] != row["id"] and new["plan_hash"] != row["plan_hash"]
    original = await detail(c, row["id"])
    assert original["snapshot"] == row["snapshot"] and original["plan_hash"] == row["plan_hash"]
    await approve_and_finish(c, new)
    assert c["store"].snapshot(c["tenant"])["balance_cents"] == 9994400


async def purchased_unassigned(c):
    # Quantity two, no assigned people: buying stock is permitted, delivery remains incomplete.
    row = (await submit(c, [("ci-seat", 2)], expected=11000)).json()
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).status_code == 200
    assert await drive(c, row["id"]) == "blocked"
    result = await detail(c, row["id"])
    assert result["procurement_result"]["status"] == "purchased_unassigned"
    assert not c["store"].snapshot(c["tenant"])["seats"]
    return result, result["procurement_result"]["orders"][0]


async def test_idle_license_reuse_delivers_without_a_second_charge(procurement):
    c = procurement
    original, oid = await purchased_unassigned(c)
    available = await c["client"].get("/v1/procurement/available-licenses", headers=auth("emp"))
    assert available.status_code == 200, available.text
    assert any(x["order_id"] == oid and x["available"] == 2 for x in available.json()["items"])
    response = await post(
        c,
        f"/v1/procurement/requests/{original['id']}/revise",
        {
            "text": "交付原许可",
            "purpose": "分配已有许可",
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
    assert response.status_code == 200, response.text
    new = response.json()
    assert not new["snapshot"]["procurement"]["quotes"]
    assert (await decide(c, new["id"], new["plan_hash"], "procurement", "lead")).status_code == 200
    assert await drive(c, new["id"]) == "succeeded"
    state = c["store"].snapshot(c["tenant"])
    assert len(state["orders"]) == 1 and len(state["seats"]) == 1
    assert state["balance_cents"] == 9989000
    assert len([e for e in (await ledger(c))["items"] if e["entry_type"] == "purchase"]) == 1


async def test_refund_workflow_requires_two_signers_and_posts_only_once(procurement):
    c = procurement
    original, oid = await purchased_unassigned(c)
    key = str(uuid4())
    body = {"order_id": oid, "amount_cents": 5000, "reason": "未开通部分退款"}
    response = await post(c, f"/v1/procurement/requests/{original['id']}/refunds", body, key=key)
    assert response.status_code == 200, response.text
    row = response.json()
    assert [g["gate_id"] for g in row["gates"]] == ["procurement", "finance"]
    assert (await decide(c, row["id"], row["plan_hash"], "procurement", "lead")).status_code == 200
    assert await drive(c, row["id"]) == "awaiting_approval"
    assert not c["store"].snapshot(c["tenant"])["refunds"]
    assert (await decide(c, row["id"], row["plan_hash"], "finance", "finance")).status_code == 200
    assert await drive(c, row["id"]) == "succeeded"
    replay = await post(c, f"/v1/procurement/requests/{original['id']}/refunds", body, key=key)
    assert replay.status_code == 200 and replay.json()["id"] == row["id"]
    assert await drive(c, row["id"]) == "succeeded"
    state = c["store"].snapshot(c["tenant"])
    assert len(state["refunds"]) == 1 and state["balance_cents"] == 9994000
    assert (await ledger(c))["journal_total_cents"] == 9994000


async def test_activated_refund_is_owned_manual_review_without_credit(procurement):
    c = procurement
    row = (await submit(c, [("ci-seat", 1)], expected=5500)).json()
    await approve_and_finish(c, row)
    oid = (await detail(c, row["id"]))["procurement_result"]["orders"][0]
    response = await post(
        c,
        f"/v1/procurement/requests/{row['id']}/refunds",
        {"order_id": oid, "amount_cents": 5500, "reason": "核实按月比例"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "manual_review_required"
    assert response.json()["owner_id"] == "finance"
    state = c["store"].snapshot(c["tenant"])
    assert state["balance_cents"] == 9994500 and not state["refunds"]


async def paid_onboarding(c):
    await prepare_template(c)
    await prepare_person(c, "emp", username="p7_onboarding")
    quotes = [(await quote(c, item, 1)).json() for item in ("sandbox-seat", "ci-seat")]
    body = {
        "text": "入职并采购开发工具",
        "today": business_today().isoformat(),
        "target_person_ids": ["emp"],
        "facts": {"paid_item": "untrusted", "unit_price_cents": 1},
        "procurement": {
            "purpose": "入职完整工具需求",
            "expected_total_cents": 505400,
            "lines": [
                {"item_id": q["item_id"], "quantity": 1, "quote": q["quote"]} for q in quotes
            ],
        },
    }
    preview = await post(c, "/v1/plans/preview", body)
    assert preview.status_code == 200, preview.text
    result = preview.json()
    assert result["procurement"]["total_cents"] == 505400, result
    response = await post(
        c,
        "/v1/approval-requests",
        {
            **body,
            "auto_execute": True,
            "confirmed_plan_digest": result["confirmation_digest"],
            "auto_confirmation": result["auto_confirmation"],
        },
    )
    assert response.status_code == 200, response.text
    row = response.json()
    assert [g["gate_id"] for g in row["gates"]] == ["foundation", "procurement", "finance"]
    before = c["store"].snapshot(c["tenant"])
    for gate in ("foundation", "procurement"):
        r = await decide(c, row["id"], row["plan_hash"], gate, "lead")
        assert r.status_code == 200, r.text
        assert await drive(c, row["id"]) == "awaiting_approval", await detail(c, row["id"])
        state = c["store"].snapshot(c["tenant"])
        assert (
            state["orders"] == before["orders"]
            and state["balance_cents"] == before["balance_cents"]
        )
    assert (await decide(c, row["id"], row["plan_hash"], "finance", "finance")).status_code == 200
    outcome = await drive(c, row["id"])
    current = await detail(c, row["id"])
    assert outcome == "succeeded", (
        current.get("waiting_reason"),
        [
            (e["step_id"], e["status"], e.get("code"))
            for e in (current.get("execution") or {}).get("steps", [])
        ],
    )
    state = c["store"].snapshot(c["tenant"])
    assert len(state["orders"]) == len(state["seats"]) == 2
    assert state["balance_cents"] == 9494600
    user = next(u for u in state["users"].values() if u["username"] == "p7_onboarding")
    assert all(s["user_id"] == user["id"] for s in state["seats"].values())
    return row


async def test_paid_p5_uses_one_aggregate_quote_approval_payment_and_delivery(procurement):
    await paid_onboarding(procurement)


async def test_paid_p5_seat_expiry_uses_original_grant_without_disabling_other_access(procurement):
    import asyncio

    from core.access_lifecycle.personnel import stable_id

    c = procurement
    row = await paid_onboarding(c)
    # Reuse the P6 fixture's explicitly configured cross-system inventory coordinator.
    # Production role capabilities stay unchanged; plain security still cannot read money.
    settings = c["holder"][0]
    c["holder"][0] = settings.model_copy(
        update={
            "auth_credentials": [
                i.model_copy(
                    update={
                        "roles": [*i.roles, "security_admin"],
                        "capabilities": [*i.capabilities, "finance.preview_balance"],
                    }
                )
                if i.user_id == "finance"
                else i
                for i in settings.auth_credentials
            ]
        }
    )
    # Declare unrelated fixture inventory through the existing management API.
    # New P5 account facts are already receipt-backed; the older purchase fixture
    # account deliberately omitted receiver eligibility, and the seeded repo has
    # no declared owner. Confirm a permanent lead owner separately from permissions.
    async with c["service"].connection() as conn:
        account = await (
            await conn.execute(
                "SELECT a.* FROM mockcorp_accounts a JOIN asset_account_links l "
                "USING(tenant,system,external_id) WHERE a.tenant=%s AND a.system='money' "
                "AND l.person_id='emp' AND a.data->>'receive_eligible' IS NULL",
                (c["tenant"],),
            )
        ).fetchone()
        lead_account = await (
            await conn.execute(
                "SELECT identity_user_id FROM mockcorp_accounts a JOIN asset_account_links l "
                "USING(tenant,system,external_id) WHERE a.tenant=%s AND a.system='money' "
                "AND l.person_id='lead'",
                (c["tenant"],),
            )
        ).fetchone()
    if account:
        declared = await c["client"].put(
            "/v1/assets/accounts",
            headers=auth("security"),
            json={
                "system": "money",
                "external_id": account["external_id"],
                "department_id": account["department_id"],
                "identity_user_id": account["identity_user_id"],
                "kind": "personnel",
                "protected": False,
                "receive_eligible": True,
                "expected_version": account["version"],
            },
        )
        assert declared.status_code == 200, declared.text
    from apps.mockcorp.service import MockCorp

    provider = MockCorp(c["store"], c["store"].settings)
    mailbox = provider.execute(
        c["tenant"],
        "identity.create_mailbox",
        {"user_id": lead_account["identity_user_id"], "email": "permanent_lead@example.com"},
        key="p7-permanent-lead-mailbox",
        actor="seed:isolated-test",
    )
    assert mailbox.status == 201, mailbox.body
    owner_member = provider.execute(
        c["tenant"],
        "code.invite_member",
        {
            "repo_id": c["refs"]["front", "repo_id"],
            "user_id": lead_account["identity_user_id"],
            "permission": "read",
        },
        key="p7-permanent-lead",
        actor="seed:isolated-test",
    )
    assert owner_member.status == 201, owner_member.body
    for path, body in (
        (
            "accounts",
            {
                "system": "code",
                "external_id": "permanent-lead",
                "department_id": "front",
                "identity_user_id": lead_account["identity_user_id"],
                "kind": "personnel",
                "protected": False,
                "receive_eligible": True,
                "expected_version": 0,
            },
        ),
        (
            "mappings",
            {
                "system": "code",
                "external_id": "permanent-lead",
                "person_id": "lead",
                "expected_version": 0,
            },
        ),
    ):
        declared = await c["client"].put("/v1/assets/" + path, headers=auth("security"), json=body)
        assert declared.status_code == 200, declared.text
    declared = await c["client"].put(
        "/v1/assets/metadata",
        headers=auth("security"),
        json={
            "system": "code",
            "resource_id": c["refs"]["front", "repo_id"],
            "department_id": "front",
            "expected_version": 0,
            "facts": {"owner_account_ids": ["permanent-lead"], "ownership_complete": True},
        },
    )
    assert declared.status_code == 200, declared.text
    before = c["store"].snapshot(c["tenant"])
    async with c["service"].connection() as conn:
        grant = await (
            await conn.execute(
                "SELECT * FROM onboarding_temporary_grants WHERE request_id=%s AND system='money' "
                "ORDER BY id LIMIT 1",
                (row["id"],),
            )
        ).fetchone()
        assert grant, "paid delivery must produce the existing P5/P6 temporary grant"
        await conn.execute(
            "UPDATE onboarding_temporary_grants SET expires_at=issued_at+interval '1 second' "
            "WHERE id=%s",
            (grant["id"],),
        )
    await asyncio.sleep(1.1)
    response = await c["client"].post(
        f"/v1/personnel/temporary-grants/{grant['id']}/expiry-authorization",
        headers=auth("security"),
        json={"expected_version": grant["grant_version"]},
    )
    assert response.status_code == 200, response.text
    due = "personnel:" + stable_id(f"expiry:{grant['id']}:{grant['grant_version']}")
    assert due in await c["jobs"].due()
    await c["jobs"].run(due)
    result = await c["client"].get(
        "/v1/personnel/requests/" + due.split(":", 1)[1], headers=auth("emp")
    )
    async with c["service"].connection() as conn:
        inventories = await (
            await conn.execute(
                "SELECT result FROM asset_inventory_snapshots WHERE tenant=%s", (c["tenant"],)
            )
        ).fetchall()
    assert result.status_code == 200 and result.json()["reason"] is None, (
        result.text,
        [
            {s: v.get("unknown_reasons") for s, v in i["result"]["systems"].items()}
            for i in inventories
        ],
    )
    execution = result.json()["execution"]
    assert execution and execution["current_gate"] == "access", result.text
    await c["jobs"].run(execution["id"])
    await c["jobs"].due()
    async with c["service"].connection() as conn:
        stored = await (
            await conn.execute(
                "SELECT status FROM onboarding_temporary_grants WHERE id=%s", (grant["id"],)
            )
        ).fetchone()
        effects = await (
            await conn.execute(
                "SELECT operation FROM mockcorp_asset_effects WHERE request_id=%s",
                (execution["id"],),
            )
        ).fetchall()
    assert stored["status"] == "expired"
    assert [e["operation"] for e in effects] == ["money.unbind_seat"]
    state = c["store"].snapshot(c["tenant"])
    assert sum(s["active"] for s in state["seats"].values()) == 1
    assert state["users"] == before["users"] and state["members"] == before["members"]
    assert state["balance_cents"] == before["balance_cents"] and not state["refunds"]


async def test_group_demand_pays_once_and_single_person_p5_binds_original_orders(procurement):
    c = procurement
    await prepare_template(c)
    for person in ("emp", "peer"):
        await prepare_person(c, person, username="group_" + person)
    q = (await quote(c, "sandbox-seat", 2, "hr")).json()
    response = await post(
        c,
        "/v1/procurement/requests",
        {
            "text": "多人入职整单",
            "purpose": "两人完整沙箱需求",
            "expected_total_cents": 999800,
            "onboarding_person_ids": ["emp", "peer"],
            "lines": [{"item_id": "sandbox-seat", "quantity": 2, "quote": q["quote"]}],
        },
        who="hr",
    )
    assert response.status_code == 200, response.text
    parent = response.json()
    assert (
        await decide(c, parent["id"], parent["plan_hash"], "procurement", "lead")
    ).status_code == 200
    assert await drive(c, parent["id"]) == "awaiting_approval"
    assert not c["store"].snapshot(c["tenant"])["orders"]
    assert (
        await decide(c, parent["id"], parent["plan_hash"], "finance", "finance")
    ).status_code == 200
    assert await drive(c, parent["id"]) == "blocked"
    before = c["store"].snapshot(c["tenant"])
    assert len(before["orders"]) == 1 and not before["seats"]
    settings = c["holder"][0]
    c["holder"][0] = settings.model_copy(
        update={
            "auth_credentials": [
                i.model_copy(update={"active": False}) if i.user_id == "finance" else i
                for i in settings.auth_credentials
            ]
        }
    )
    invalid = await post(
        c,
        "/v1/plans/preview",
        {
            "text": "已付款但财务授权撤销后不得交付",
            "today": business_today().isoformat(),
            "facts": {},
            "target_person_ids": ["emp"],
            "procurement": {"demand_request_id": parent["id"]},
        },
    )
    assert invalid.status_code == 403, invalid.text
    assert c["store"].snapshot(c["tenant"])["balance_cents"] == before["balance_cents"]
    assert not c["store"].snapshot(c["tenant"])["seats"]
    c["holder"][0] = settings
    for person in ("emp", "peer"):
        body = {
            "text": "按整单入职",
            "today": business_today().isoformat(),
            "facts": {},
            "target_person_ids": [person],
            "procurement": {"demand_request_id": parent["id"]},
        }
        preview = await post(c, "/v1/plans/preview", body, who=person)
        assert preview.status_code == 200, preview.text
        result = preview.json()
        assert result["procurement"]["total_cents"] == 999800
        assert not any(s["operation"] == "money.create_order" for s in result["plan"]["steps"])
        created = await post(
            c,
            "/v1/approval-requests",
            {
                **body,
                "auto_execute": True,
                "confirmed_plan_digest": result["confirmation_digest"],
                "auto_confirmation": result["auto_confirmation"],
            },
            who=person,
        )
        assert created.status_code == 200, created.text
        row = created.json()
        for gate in ("foundation", "procurement"):
            reply = await decide(c, row["id"], row["plan_hash"], gate, "lead")
            assert reply.status_code == 200, reply.text
            assert await drive(c, row["id"]) == "awaiting_approval", await detail(
                c, row["id"], person
            )
        assert (
            await decide(c, row["id"], row["plan_hash"], "finance", "finance")
        ).status_code == 200
        assert await drive(c, row["id"]) == "succeeded", await detail(c, row["id"], person)
    state = c["store"].snapshot(c["tenant"])
    assert len(state["orders"]) == 1 and len(state["seats"]) == 2
    assert state["balance_cents"] == 9000200
    assert len([e for e in (await ledger(c))["items"] if e["entry_type"] == "purchase"]) == 1
