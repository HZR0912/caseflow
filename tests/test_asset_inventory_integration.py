"""Real PostgreSQL/OPA/API/persistent synthetic provider, including protocol faults."""

import json
import time

import httpx
import pytest
import pytest_asyncio
from apps.api.assets import get_inventory_service
from apps.api.auth import subject_from_credential
from apps.mockcorp.domain import Changes
from apps.mockcorp.service import MockCorp
from apps.mockcorp.store import Outcome, Reply
from core.assets.auth import HEADER
from core.assets.contracts import InventoryPageRequest, InventoryRequest
from core.assets.service import InventoryService

from tests.test_p0_p1_http_closure import auth, closed, opa_server  # noqa: F401

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def assets(closed, request):  # noqa: F811
    c = closed
    settings = c["holder"][0]
    credentials = [
        i.model_copy(update={"capabilities": [*i.capabilities, "assets.manage"]})
        if i.user_id == "security"
        else i.model_copy(update={"capabilities": [*i.capabilities, "finance.preview_balance"]})
        if i.user_id == "finance"
        else i
        for i in settings.auth_credentials
    ]
    c["holder"][0] = settings.model_copy(update={"auth_credentials": credentials})
    c["subjects"] = {i.user_id: subject_from_credential(i) for i in credentials}
    service = InventoryService(
        c["service"],
        settings.provider_grant_secret.get_secret_value(),
        "http://provider",
        client=c["provider"],
    )
    c["api"].dependency_overrides[get_inventory_service] = lambda: service
    c["inventory"] = service
    provider = MockCorp(c["store"], c["store"].settings)
    ids = {"users": [], "mailboxes": [], "members": [], "tickets": [], "orders": [], "seats": []}

    def seed(op, args):
        reply = provider.execute(
            c["tenant"],
            op,
            args,
            key="assets-seed-" + str(len(seed.calls)),
            actor="seed:isolated-test",
        )
        assert reply.status == 201, reply.body
        seed.calls.append(reply)
        return reply.body["result"]["id"]

    seed.calls = []
    for index in range(3):
        uid = seed(
            "identity.create_user", {"username": f"inventory{index}", "display_name": "Same"}
        )
        ids["users"].append(uid)
        ids["mailboxes"].append(
            seed(
                "identity.create_mailbox",
                {"user_id": uid, "email": f"inventory{index}@example.com"},
            )
        )
        ids["members"].append(
            seed(
                "code.invite_member",
                {
                    "repo_id": c["refs"]["front", "repo_id"],
                    "user_id": uid,
                    "permission": "admin" if index == 0 else "read",
                },
            )
        )
        ids["tickets"].append(
            seed(
                "ticket.create_ticket",
                {
                    "project_id": c["refs"]["front", "project_id"],
                    "title": f"inventory-{index}",
                    "assignee_id": uid,
                },
            )
        )
        oid = seed("money.create_order", {"item": "seat", "quantity": 3, "unit_price_cents": 100})
        ids["orders"].append(oid)
        ids["seats"].append(seed("money.bind_seat", {"order_id": oid, "user_id": uid}))
        for system in ("identity", "code", "ticket", "money"):
            account = uid if system == "identity" else f"{system}-{index}"
            response = await c["client"].put(
                "/v1/assets/accounts",
                headers=auth("security"),
                json={
                    "system": system,
                    "external_id": account,
                    "department_id": "front",
                    "identity_user_id": uid,
                    "kind": "personnel",
                    "protected": index == 0,
                    "protection_reasons": ["break_glass_review"] if index == 0 else [],
                    "sessions_complete": True,
                    "receive_eligible": True,
                    "expected_version": 0,
                },
            )
            assert response.status_code == 200, response.text
            response = await c["client"].put(
                "/v1/assets/mappings",
                headers=auth("security"),
                json={
                    "system": system,
                    "external_id": account,
                    "person_id": "emp",
                    "expected_version": 0,
                },
            )
            assert response.status_code == 200, response.text
        response = await c["client"].put(
            "/v1/assets/metadata",
            headers=auth("security"),
            json={
                "system": "money",
                "resource_id": oid,
                "department_id": "front",
                "expected_version": 0,
                "facts": {
                    "currency": "CNY",
                    "cost_department_id": "front",
                    "subscription_id": "sub-" + oid,
                    "subscription_status": "active",
                    "renewal": "enabled",
                    "next_charge_cents": 300,
                    "next_charge_at": "2026-11-28T00:00:00Z",
                    "costs_complete": True,
                },
            },
        )
        assert response.status_code == 200, response.text
    initial_owners = getattr(request, "param", {}).get("owners", ["code-1"])
    if initial_owners is not None:
        response = await c["client"].put(
            "/v1/assets/metadata",
            headers=auth("security"),
            json={
                "system": "code",
                "resource_id": c["refs"]["front", "repo_id"],
                "department_id": "front",
                "expected_version": 0,
                "facts": {"owner_account_ids": initial_owners, "ownership_complete": True},
            },
        )
        assert response.status_code == 200, response.text

    # Explicit synthetic legacy fixture through the persistent store's domain
    # transaction. This seeds a closed historical ticket, not a fake API success.
    def legacy_closed(state, receipt):
        value = state["tickets"][ids["tickets"][2]]
        Changes(state).put("tickets", {**value, "status": "closed"})
        return Outcome(Reply(200, {"fixture": "legacy_closed_ticket"}), persist=True)

    c["store"].transact(
        c["tenant"], "seed-legacy-closed", legacy_closed, operation="seed.legacy_ticket"
    )
    c["asset_ids"] = ids
    yield c


async def collect(c, who="finance", person="emp", page_size=2):
    response = await c["client"].post(
        "/v1/assets/inventories",
        headers=auth(who),
        json={"person_id": person, "page_size": page_size},
    )
    assert response.status_code == 200, response.text
    return response.json()


def receipt_count(c):
    with c["store"]._connect() as conn:
        return conn.execute(
            "SELECT count(*) FROM mockcorp_receipts WHERE tenant=%s", (c["tenant"],)
        ).fetchone()[0]


async def test_four_system_multipage_exact_ids_and_readonly(assets):
    c = assets
    before, receipts = c["store"].snapshot(c["tenant"]), receipt_count(c)
    result = await collect(c)
    assert result["complete"] and result["status"] == "complete", result
    assert result["consistency"] == "per_system_observations"
    assert result["usable_for_destructive_execution"] is False
    expected = {
        "identity": {
            *("account:" + i for i in c["asset_ids"]["users"]),
            *("mailbox:" + i for i in c["asset_ids"]["mailboxes"]),
        },
        "code": {
            "account:code-0",
            "account:code-1",
            "account:code-2",
            "repository:" + c["refs"]["front", "repo_id"],
            *("membership:" + i for i in c["asset_ids"]["members"]),
        },
        "ticket": {
            "account:ticket-0",
            "account:ticket-1",
            "account:ticket-2",
            "project:" + c["refs"]["front", "project_id"],
            *("ticket:" + i for i in c["asset_ids"]["tickets"]),
        },
        "money": {
            "account:money-0",
            "account:money-1",
            "account:money-2",
            *("license:" + i for i in c["asset_ids"]["orders"]),
            *("user_binding:" + i for i in c["asset_ids"]["seats"]),
        },
    }
    for system, ids in expected.items():
        observed = result["systems"][system]
        assert observed["pages"] > 1 and observed["complete"]
        assert {i["id"] for i in observed["items"]} == ids
        assert all(i["version"] and i["observed_at"] for i in observed["items"])
        assert any(i["protected"] for i in observed["items"])
    repo = next(i for i in result["systems"]["code"]["items"] if i["resource_type"] == "repository")
    assert repo["facts"]["owner_account_ids"] == ["code-1"]  # admin member is not Owner
    tickets = [
        i["facts"] for i in result["systems"]["ticket"]["items"] if i["resource_type"] == "ticket"
    ]
    assert sum(i["unfinished"] for i in tickets) == 2
    license_item = next(
        i for i in result["systems"]["money"]["items"] if i["resource_type"] == "license"
    )
    assert license_item["facts"]["available_pool"] == 2
    assert license_item["facts"]["subscription_status"] == "active"
    assert license_item["facts"]["pool_return_is_cancellation"] is False
    assert license_item["facts"]["binding_is_refund"] is False
    saved = await c["client"].get("/v1/assets/inventories/" + result["id"], headers=auth("finance"))
    assert saved.status_code == 200 and saved.json()["systems"] == result["systems"]
    assert c["store"].snapshot(c["tenant"]) == before and receipt_count(c) == receipts


async def test_employee_finance_feedback_and_specialist_system_scope(assets):
    c = assets
    employee = await collect(c, "emp")
    assert not employee["complete"]
    assert "financial_details_restricted" in employee["systems"]["money"]["unknown_reasons"]
    text = json.dumps(employee)
    assert all(
        k not in text
        for k in ("balance_cents", "available_pool", "purchased_cents", "next_charge_cents")
    )
    hr = await collect(c, "hr")
    assert hr["systems"]["identity"]["complete"]
    assert all(hr["systems"][s]["status"] == "forbidden" for s in ("code", "ticket", "money"))
    sec = await collect(c, "security")
    assert sec["systems"]["money"]["status"] == "forbidden"


async def test_scope_snapshot_and_registry_denials(assets):
    c = assets
    snapshot = await collect(c, "emp")
    for who, target in (("emp", "peer"), ("other", "emp"), ("lead", "back_emp")):
        response = await c["client"].post(
            "/v1/assets/inventories", headers=auth(who), json={"person_id": target}
        )
        assert response.status_code == 403
    for who in ("peer", "other", "admin"):
        response = await c["client"].get(
            "/v1/assets/inventories/" + snapshot["id"], headers=auth(who)
        )
        assert response.status_code == 404
    response = await c["client"].put(
        "/v1/assets/mappings",
        headers=auth("emp"),
        json={
            "system": "code",
            "external_id": "code-0",
            "person_id": "peer",
            "expected_version": 0,
        },
    )
    assert response.status_code == 403
    # No implicit admin mapping-management capability.
    response = await c["client"].put(
        "/v1/assets/mappings",
        headers=auth("admin"),
        json={
            "system": "code",
            "external_id": "code-0",
            "person_id": "peer",
            "expected_version": 0,
        },
    )
    assert response.status_code == 403


@pytest.mark.parametrize("assets", [{"owners": ["code-1", "code-2"]}], indirect=True)
async def test_missing_conflict_coowner_and_unknown_legacy(assets):
    c = assets
    missing = await collect(c, "peer", "peer")
    assert all("missing_mapping" in s["unknown_reasons"] for s in missing["systems"].values())
    response = await c["client"].put(
        "/v1/assets/mappings",
        headers=auth("security"),
        json={
            "system": "identity",
            "external_id": c["asset_ids"]["users"][0],
            "person_id": "peer",
            "expected_version": 0,
        },
    )
    assert response.status_code == 200
    conflicted = await collect(c)
    assert "conflicting_mapping" in conflicted["systems"]["identity"]["unknown_reasons"]
    assert not conflicted["complete"]
    # Co-ownership is initialized once, never installed by changing effective Owners.
    owners = await collect(c)
    repo = next(i for i in owners["systems"]["code"]["items"] if i["resource_type"] == "repository")
    assert repo["facts"]["owner_account_ids"] == ["code-1", "code-2"]


async def test_authorized_confirmed_absence_is_distinct_from_missing_mapping(assets):
    c = assets
    missing = await collect(c, "peer", "peer")
    assert not missing["complete"]
    denied = await c["client"].put(
        "/v1/assets/coverage",
        headers=auth("peer"),
        json={
            "person_id": "peer",
            "system": "identity",
            "status": "confirmed_none",
            "expected_version": 0,
        },
    )
    assert denied.status_code == 403
    for system in ("identity", "code", "ticket", "money"):
        saved = await c["client"].put(
            "/v1/assets/coverage",
            headers=auth("security"),
            json={
                "person_id": "peer",
                "system": system,
                "status": "confirmed_none",
                "expected_version": 0,
            },
        )
        assert saved.status_code == 200, saved.text
    confirmed = await collect(c, "peer", "peer")
    assert confirmed["complete"] and confirmed["status"] == "complete"
    assert all(
        s["complete"] and not s["items"] and not s["unknown_reasons"]
        for s in confirmed["systems"].values()
    )
    conflict = await c["client"].put(
        "/v1/assets/coverage",
        headers=auth("security"),
        json={
            "person_id": "emp",
            "system": "identity",
            "status": "confirmed_none",
            "expected_version": 0,
        },
    )
    assert conflict.status_code == 409
    revoked = await c["client"].put(
        "/v1/assets/coverage",
        headers=auth("security"),
        json={
            "person_id": "peer",
            "system": "identity",
            "status": "unknown",
            "expected_version": 1,
        },
    )
    assert revoked.status_code == 200
    read = await c["client"].get("/v1/assets/inventories/" + confirmed["id"], headers=auth("peer"))
    assert read.status_code == 403


async def test_provider_grant_replay_binding_expiry_and_revocation(assets):
    c = assets
    service = c["inventory"]
    _scope, token = await service.issue(
        c["subjects"]["emp"], InventoryRequest(person_id="emp", page_size=2)
    )
    body = {"person_id": "emp", "system": "identity", "page_size": 2}

    async def page(body=body, token=token, who="emp"):
        return await c["provider"].post(
            "/v1/inventory/page", headers={**auth(who), HEADER: token}, json=body
        )

    assert (await page(token="")).status_code == 403
    first, second = await page(), await page()
    assert first.status_code == second.status_code == 200
    assert [i["id"] for i in first.json()["items"]] == [i["id"] for i in second.json()["items"]]
    assert (await page({**body, "person_id": "peer"})).status_code == 403
    assert (await page({**body, "page_size": 3})).status_code == 403
    assert (await page(who="peer")).status_code == 403
    grant = service.signer.verify(token, c["subjects"]["emp"], InventoryPageRequest(**body))
    expired = grant.model_copy(
        update={"issued_at": time.time() - 200, "expires_at": time.time() - 80}
    )
    assert (await page(token=service.signer.sign(expired))).status_code == 403
    # Same opaque token now resolves to a different tenant at the HTTP boundary.
    credential = next(i for i in c["holder"][0].auth_credentials if i.user_id == "emp")
    c["holder"][0] = c["holder"][0].model_copy(
        update={
            "auth_credentials": [
                i.model_copy(update={"tenant": "other-tenant"}) if i.user_id == "emp" else i
                for i in c["holder"][0].auth_credentials
            ]
        }
    )
    assert (await page()).status_code == 403
    c["holder"][0] = c["holder"][0].model_copy(
        update={
            "auth_credentials": [
                credential if i.user_id == "emp" else i for i in c["holder"][0].auth_credentials
            ]
        }
    )
    # Trusted organization mutation is a revocation, not a fabricated read result.
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE org_members SET active=false WHERE tenant=%s AND id='emp'", (c["tenant"],)
        )
    assert (await page()).status_code == 403


@pytest.mark.parametrize(
    "fault", ["timeout", "forbidden", "gap", "loop", "truncate", "version", "invalid"]
)
async def test_partial_protocol_failures_preserve_known_results(assets, fault):
    c = assets
    original = c["provider"]
    calls = 0

    async def handle(request):
        nonlocal calls
        value = json.loads(request.content)
        response = await original.post(request.url.path, json=value, headers=request.headers)
        if value["system"] != "ticket":
            return response
        calls += 1
        if fault == "timeout":
            raise httpx.ReadTimeout("synthetic transport timeout")
        if fault == "forbidden":
            return httpx.Response(403, json={"detail": "injected_denial"})
        data = response.json()
        if fault == "gap" and calls == 2:
            data["offset"] += 1
        if fault == "loop" and calls == 2:
            data["next_cursor"] = value["cursor"]
        if fault == "truncate":
            data["complete"], data["next_cursor"] = True, None
        if fault == "version" and calls == 2:
            data["version"] = "changed"
        if fault == "invalid":
            data["total"] = "wrong-type"
        return httpx.Response(200, json=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        c["inventory"].client = client
        before, receipts = c["store"].snapshot(c["tenant"]), receipt_count(c)
        result = await collect(c)
    assert result["status"] == "partial" and not result["complete"]
    assert not result["usable_for_destructive_execution"]
    assert not result["systems"]["ticket"]["complete"]
    assert result["systems"]["identity"]["complete"]
    assert c["store"].snapshot(c["tenant"]) == before and receipt_count(c) == receipts


async def test_real_resource_version_mutation_invalidates_cursor(assets):
    c = assets
    _scope, token = await c["inventory"].issue(
        c["subjects"]["emp"], InventoryRequest(person_id="emp", page_size=2)
    )
    body = {"person_id": "emp", "system": "code", "page_size": 2}
    first = await c["provider"].post(
        "/v1/inventory/page", headers={**auth("emp"), HEADER: token}, json=body
    )
    assert first.status_code == 200
    supplier = MockCorp(c["store"], c["store"].settings)
    reply = supplier.execute(
        c["tenant"],
        "code.set_permission",
        {
            "repo_id": c["refs"]["front", "repo_id"],
            "user_id": c["asset_ids"]["users"][1],
            "permission": "write",
        },
        key="mutate-version",
        actor="seed:isolated-test",
    )
    assert reply.status == 200
    second = await c["provider"].post(
        "/v1/inventory/page",
        headers={**auth("emp"), HEADER: token},
        json={**body, "cursor": first.json()["next_cursor"]},
    )
    assert second.status_code == 409


async def test_persisted_snapshot_revoked_on_capability_or_mapping_change(assets):
    c = assets
    result = await collect(c, "emp")
    response = await c["client"].put(
        "/v1/assets/mappings",
        headers=auth("security"),
        json={
            "system": "code",
            "external_id": "code-1",
            "person_id": "emp",
            "status": "retired",
            "expected_version": 1,
        },
    )
    assert response.status_code == 200
    read = await c["client"].get("/v1/assets/inventories/" + result["id"], headers=auth("emp"))
    assert read.status_code == 403


async def test_unknown_account_protection_and_legacy_subscription(assets):
    c = assets
    response = await c["client"].put(
        "/v1/assets/accounts",
        headers=auth("security"),
        json={
            "system": "identity",
            "external_id": c["asset_ids"]["users"][0],
            "department_id": "front",
            "identity_user_id": c["asset_ids"]["users"][0],
            "kind": "emergency",
            "protected": False,
            "protection_reasons": ["emergency_account"],
            "expected_version": 1,
        },
    )
    assert response.status_code == 200
    response = await c["client"].put(
        "/v1/assets/metadata",
        headers=auth("security"),
        json={
            "system": "money",
            "resource_id": c["asset_ids"]["orders"][0],
            "department_id": "front",
            "expected_version": 1,
            "facts": {"currency": "CNY", "cost_department_id": "front"},
        },
    )
    assert response.status_code == 200
    result = await collect(c)
    assert not result["complete"]
    emergency = next(
        i
        for i in result["systems"]["identity"]["items"]
        if i["id"] == "account:" + c["asset_ids"]["users"][0]
    )
    assert emergency["protected"] and "session_inventory_unknown" in emergency["unknown_reasons"]
    assert {"subscription_unknown", "future_costs_unknown"} <= set(
        result["systems"]["money"]["unknown_reasons"]
    )


async def test_grant_revoked_by_mapping_and_current_role_change(assets):
    c = assets
    _, token = await c["inventory"].issue(
        c["subjects"]["finance"], InventoryRequest(person_id="emp", page_size=2)
    )
    request = {"person_id": "emp", "system": "money", "page_size": 2}

    async def read():
        return await c["provider"].post(
            "/v1/inventory/page", headers={**auth("finance"), HEADER: token}, json=request
        )

    assert (await read()).status_code == 200
    c["holder"][0] = c["holder"][0].model_copy(
        update={
            "auth_credentials": [
                i.model_copy(update={"roles": [], "capabilities": []})
                if i.user_id == "finance"
                else i
                for i in c["holder"][0].auth_credentials
            ]
        }
    )
    assert (await read()).status_code == 403
    _, employee_token = await c["inventory"].issue(
        c["subjects"]["emp"], InventoryRequest(person_id="emp", page_size=2)
    )
    changed = await c["client"].put(
        "/v1/assets/mappings",
        headers=auth("security"),
        json={
            "system": "identity",
            "external_id": c["asset_ids"]["users"][0],
            "person_id": "emp",
            "status": "disputed",
            "expected_version": 1,
        },
    )
    assert changed.status_code == 200
    response = await c["provider"].post(
        "/v1/inventory/page",
        headers={**auth("emp"), HEADER: employee_token},
        json={**request, "system": "identity"},
    )
    assert response.status_code == 403


async def test_supplier_opa_unavailable_fails_closed(assets):
    c = assets
    c["holder"][0] = c["holder"][0].model_copy(
        update={"opa_url": "http://127.0.0.1:1", "opa_timeout_s": 0.1}
    )
    result = await collect(c)
    assert not result["complete"]
    assert all(
        s["status"] == "supplier_unavailable" and not s["items"] for s in result["systems"].values()
    )


async def test_cross_department_resources_are_not_returned_as_complete(assets):
    c = assets
    supplier = MockCorp(c["store"], c["store"].settings)
    ticket = supplier.execute(
        c["tenant"],
        "ticket.create_ticket",
        {
            "project_id": c["refs"]["back", "project_id"],
            "title": "outside-department",
            "assignee_id": c["asset_ids"]["users"][0],
        },
        key="seed-outside-project",
        actor="seed:isolated-test",
    )
    assert ticket.status == 201
    result = await collect(c)
    assert not result["complete"]
    assert "assets_outside_resource_scope" in result["systems"]["ticket"]["unknown_reasons"]
    assert ticket.body["result"]["id"] not in json.dumps(result)
    assert c["refs"]["back", "project_id"] not in json.dumps(result)
    invalid = await c["client"].post(
        "/v1/assets/inventories",
        headers=auth("emp"),
        json={
            "person_id": "emp",
            "scope": {"department_id": "back"},
        },
    )
    assert invalid.status_code == 422


async def test_unknown_source_account_and_service_protection_remain_visible(assets):
    c = assets
    for external_id, kind in (("unknown-source", "unknown"), ("service-source", "service")):
        account = await c["client"].put(
            "/v1/assets/accounts",
            headers=auth("security"),
            json={
                "system": "code",
                "external_id": external_id,
                "department_id": "front",
                "kind": kind,
                "protected": False,
                "expected_version": 0,
            },
        )
        assert account.status_code == 200
        mapping = await c["client"].put(
            "/v1/assets/mappings",
            headers=auth("security"),
            json={
                "system": "code",
                "external_id": external_id,
                "person_id": "emp",
                "expected_version": 0,
            },
        )
        assert mapping.status_code == 200
    result = await collect(c)
    unknown = {i["id"]: i for i in result["systems"]["code"]["items"]}
    assert unknown["account:unknown-source"]["protected"]
    assert "source_identity_unknown" in unknown["account:unknown-source"]["unknown_reasons"]
    assert unknown["account:service-source"]["protected"]
    assert not result["complete"]


async def test_license_outside_scope_does_not_disclose_resource_ids(assets):
    c = assets
    supplier = MockCorp(c["store"], c["store"].settings)
    order = supplier.execute(
        c["tenant"],
        "money.create_order",
        {
            "item": "legacy-other-license",
            "quantity": 1,
            "unit_price_cents": 10,
        },
        key="seed-unclassified-order",
        actor="seed:isolated-test",
    )
    assert order.status == 201
    seat = supplier.execute(
        c["tenant"],
        "money.bind_seat",
        {
            "order_id": order.body["result"]["id"],
            "user_id": c["asset_ids"]["users"][0],
        },
        key="seed-unclassified-seat",
        actor="seed:isolated-test",
    )
    assert seat.status == 201
    result = await collect(c)
    assert not result["complete"]
    assert (
        "license_department_unknown_or_outside_scope"
        in result["systems"]["money"]["unknown_reasons"]
    )
    assert order.body["result"]["id"] not in json.dumps(result)
    assert seat.body["result"]["id"] not in json.dumps(result)


async def test_mapping_manager_cannot_reclassify_other_department_identity(assets):
    c = assets
    c["holder"][0] = c["holder"][0].model_copy(
        update={
            "auth_credentials": [
                i.model_copy(
                    update={"roles": ["security_admin"], "capabilities": ["assets.manage"]}
                )
                if i.user_id == "other"
                else i
                for i in c["holder"][0].auth_credentials
            ]
        }
    )
    supplier = MockCorp(c["store"], c["store"].settings)
    user = supplier.execute(
        c["tenant"],
        "identity.create_user",
        {
            "username": "registered-back",
            "display_name": "Same",
        },
        key="seed-back-identity",
        actor="seed:isolated-test",
    )
    assert user.status == 201
    uid = user.body["result"]["id"]
    registered = await c["client"].put(
        "/v1/assets/accounts",
        headers=auth("other"),
        json={
            "system": "identity",
            "external_id": uid,
            "identity_user_id": uid,
            "department_id": "back",
            "expected_version": 0,
        },
    )
    assert registered.status_code == 200
    forbidden = await c["client"].put(
        "/v1/assets/accounts",
        headers=auth("security"),
        json={
            "system": "code",
            "external_id": "forged-front",
            "identity_user_id": uid,
            "department_id": "front",
            "expected_version": 0,
        },
    )
    assert forbidden.status_code == 403
    assert forbidden.json()["detail"] == "asset_source_identity_outside_scope"


async def test_forbidden_system_and_forged_scope_are_rejected(assets):
    import base64

    c = assets
    _, token = await c["inventory"].issue(
        c["subjects"]["security"], InventoryRequest(person_id="emp", page_size=2)
    )
    response = await c["provider"].post(
        "/v1/inventory/page",
        headers={**auth("security"), HEADER: token},
        json={"person_id": "emp", "system": "money", "page_size": 2},
    )
    assert response.status_code == 403
    payload, signature = token.split(".")
    value = json.loads(base64.urlsafe_b64decode(payload))
    value["scope"]["systems"]["money"]["allowed"] = True
    forged = base64.urlsafe_b64encode(json.dumps(value).encode()).decode() + "." + signature
    response = await c["provider"].post(
        "/v1/inventory/page",
        headers={**auth("security"), HEADER: forged},
        json={"person_id": "emp", "system": "money", "page_size": 2},
    )
    assert response.status_code == 403


async def test_real_loopback_http_inventory_and_process_restart(assets, tmp_path):
    """Two real uvicorn processes; API uses actual network HTTP to supplier."""
    import asyncio
    import os
    import socket
    import subprocess
    import sys

    c = assets
    settings = c["holder"][0]
    assert "/caseflow_verify_" in settings.database_url
    ports = []
    for _ in range(2):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            ports.append(sock.getsockname()[1])
    provider_url, api_url = [f"http://127.0.0.1:{port}" for port in ports]
    secret = settings.provider_grant_secret.get_secret_value()
    env = {
        **os.environ,
        "DATABASE_URL": settings.database_url,
        "ENV": "test",
        "OPA_URL": settings.opa_url,
        "MOCKCORP_URL": provider_url,
        "AUTH_CREDENTIALS": json.dumps(
            [i.model_dump(mode="json") for i in settings.auth_credentials]
        ),
        "PROVIDER_GRANT_SECRET": secret,
        "MOCKCORP_PROVIDER_GRANT_SECRET": secret,
        "PROVIDER_SERVICE_IDENTITY": "service",
        "PLANNING_PROVIDERS": "[]",
        "EXECUTION_ENCRYPTION_KEY": settings.execution_encryption_key.get_secret_value(),
        "OBSERVATION_ENABLED": "false",
    }
    processes = []
    async with httpx.AsyncClient(timeout=30) as client:

        async def start(module, port, name):
            output = await asyncio.to_thread(open, tmp_path / (name + ".log"), "wb")
            command = (
                [
                    sys.executable,
                    "-m",
                    "scripts.serve_api",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                ]
                if module == "apps.api.main:app"
                else [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    module,
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--loop",
                    "asyncio",
                    "--log-level",
                    "warning",
                ]
            )
            proc = await asyncio.to_thread(
                subprocess.Popen,
                command,
                env=env,
                stdout=output,
                stderr=output,
            )
            processes.append((proc, output))
            for _ in range(200):
                if proc.poll() is not None:
                    pytest.fail(
                        "HTTP process exited: "
                        + (tmp_path / (name + ".log")).read_text(errors="replace")[-2000:]
                    )
                try:
                    response = await client.get(f"http://127.0.0.1:{port}/healthz", timeout=1)
                    if response.status_code == 200:
                        return proc
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.05)
            pytest.fail("HTTP process failed to start")

        try:
            await start("apps.mockcorp.main:app", ports[0], "provider")
            api = await start("apps.api.main:app", ports[1], "api")
            before, receipts = c["store"].snapshot(c["tenant"]), receipt_count(c)
            direct = await client.post(
                provider_url + "/v1/inventory/page",
                headers=auth("emp"),
                json={"person_id": "emp", "system": "identity", "page_size": 2},
            )
            assert direct.status_code == 403
            response = await client.post(
                api_url + "/v1/assets/inventories",
                headers=auth("finance"),
                json={"person_id": "emp", "page_size": 2},
            )
            assert response.status_code == 200, response.text
            result = response.json()
            assert result["complete"] and all(s["pages"] > 1 for s in result["systems"].values())
            api.kill()
            await asyncio.to_thread(api.wait, timeout=10)
            await start("apps.api.main:app", ports[1], "api-restarted")
            saved = await client.get(
                api_url + "/v1/assets/inventories/" + result["id"], headers=auth("finance")
            )
            assert saved.status_code == 200 and saved.json()["systems"] == result["systems"]
            assert c["store"].snapshot(c["tenant"]) == before and receipt_count(c) == receipts
        finally:
            for proc, output in processes:
                if proc.poll() is None:
                    proc.kill()
                    await asyncio.to_thread(proc.wait, timeout=10)
                output.close()


def test_0014_migrates_populated_legacy_without_fabricating_facts():
    import os
    import subprocess
    import sys
    from uuid import uuid4

    import psycopg
    from apps.mockcorp.models import MockSettings

    if os.environ.get("CASEFLOW_LEGACY_MIGRATION_CHILD") != "1":
        # This test deliberately downgrades. Own a second verification database so
        # earlier lifecycle cases in the suite keep their archival protection.
        subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.verify_integration",
                "tests/test_asset_inventory_integration.py::"
                "test_0014_migrates_populated_legacy_without_fabricating_facts",
                "-q",
                "--tb=short",
            ],
            env={**os.environ, "CASEFLOW_LEGACY_MIGRATION_CHILD": "1"},
            check=True,
        )
        return

    url = os.environ["DATABASE_URL"]
    assert "/caseflow_verify_" in url
    from apps.mockcorp.store import PostgresStore

    # Generate authentic business state/receipt while the current supplier's
    # invariant tables exist. Downgrade then leaves those rows in the legacy
    # schema; running today's writer against that old schema is not supported.
    supplier = MockCorp(PostgresStore(url, MockSettings()), MockSettings())
    tenant = "legacy-assets-" + uuid4().hex
    reply = supplier.execute(
        tenant,
        "identity.create_user",
        {"username": "legacy", "display_name": "legacy"},
        key="legacy-receipt",
        actor="seed:isolated-test",
    )
    assert reply.status == 201
    state = supplier.store.snapshot(tenant)
    try:
        subprocess.run(
            [sys.executable, "-m", "alembic", "downgrade", "0013_stage_gates"], check=True
        )
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True)
        assert supplier.store.snapshot(tenant) == state
        with psycopg.connect(url) as conn:
            assert (
                conn.execute(
                    "SELECT count(*) FROM mockcorp_accounts WHERE tenant=%s", (tenant,)
                ).fetchone()[0]
                == 0
            )
            assert (
                conn.execute(
                    "SELECT count(*) FROM asset_account_links WHERE tenant=%s", (tenant,)
                ).fetchone()[0]
                == 0
            )
            assert (
                conn.execute(
                    "SELECT count(*) FROM mockcorp_asset_metadata WHERE tenant=%s", (tenant,)
                ).fetchone()[0]
                == 0
            )
            rows = conn.execute(
                "SELECT resource_id,version FROM mockcorp_resource_versions WHERE tenant=%s",
                (tenant,),
            ).fetchall()
            assert rows == [(reply.body["result"]["id"], 1)]
            saved = conn.execute(
                "SELECT response FROM mockcorp_receipts WHERE tenant=%s AND key='legacy-receipt'",
                (tenant,),
            ).fetchone()
            assert saved[0] == reply.body
    finally:
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True)
