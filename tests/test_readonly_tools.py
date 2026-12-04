"""Readonly procurement tools over the real policy, directory, catalog and stock readers."""

import asyncio
import hashlib
import json
import os
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
import respx
from apps.api.policies import corpus
from apps.api.settings import Settings
from core.graph.approval_service import ApprovalService
from core.graph.readonly_tools import (
    READONLY_TOOL_NAMES,
    ReadonlyToolBundle,
    ReadonlyToolContext,
)
from core.memory.models import OrganizationWrite
from core.memory.organization import OrganizationService
from core.memory.service import MemoryService
from core.policy.opa_client import DEFAULT_DECISION_PATH, PolicyClient, PolicySubject
from core.procurement.policy import (
    DEFAULT_POLICY_VERSION,
    DEFAULT_THRESHOLD_CENTS,
    publish_threshold,
)
from core.rag.ingest import with_context_prefixes
from core.rag.store import PolicyStore
from fastapi import FastAPI, Request
from langchain_core.tools import StructuredTool
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from tests.test_p0_p1_http_closure import opa_server

__all__ = ["opa_server"]
OPA = "http://opa.test"
SUPPLIER = "http://supplier.test/v1/money/catalog"
POLICY_QUERY = "采购金额分级"
EMPTY = {"status": "empty", "items": [], "source_ids": []}
ALLOW = {"result": {"allow": True, "reason": "allowed", "disposition": "auto"}}


def bundle(app, service, subject):
    return ReadonlyToolBundle(
        ReadonlyToolContext(
            request=Request({"type": "http", "app": app}), subject=subject, approvals=service
        )
    )


def tool(tools, name):
    return next(reader for reader in tools.tools if reader.name == name)


@pytest_asyncio.fixture
async def unconfigured():
    app = FastAPI()
    policy = PolicyClient(OPA)
    app.state.policy = policy
    service = ApprovalService("postgresql://unused", policy)
    try:
        yield bundle(app, service, PolicySubject(id="emp", role="employee", tenant="local"))
    finally:
        await policy.aclose()


def test_bundle_exposes_original_readonly_context(unconfigured):
    context = unconfigured.context
    tools = ReadonlyToolBundle(context)
    assert tools.context is context
    with pytest.raises(AttributeError):
        tools.context = context
    with pytest.raises(FrozenInstanceError):
        tools.context.subject = PolicySubject(id="other", role="employee")


async def test_only_five_async_tools_and_schema_is_the_runtime_contract(unconfigured):
    expected = {
        "search_policy": {"query", "as_of", "doc_keys"},
        "read_catalog": {"query"},
        "read_reusable_licenses": {"item_id"},
        "read_budget_threshold": {"tenant"},
        "read_authorized_people": {"query"},
    }
    assert frozenset(expected) == READONLY_TOOL_NAMES
    tools = unconfigured
    assert [reader.name for reader in tools.tools] == list(expected)
    for reader, schema in zip(tools.tools, tools.tool_schemas(), strict=True):
        assert isinstance(reader, StructuredTool) and asyncio.iscoroutinefunction(reader.coroutine)
        assert schema == {
            "type": "function",
            "function": {
                "name": reader.name,
                "description": reader.description,
                "parameters": reader.args_schema.model_json_schema(),
            },
        }
        assert set(schema["function"]["parameters"]["properties"]) == expected[reader.name]
        assert schema["function"]["parameters"]["additionalProperties"] is False
    with pytest.raises(ValidationError):
        await tool(tools, "read_catalog").ainvoke({"query": "", "subject": "other"})
    with pytest.raises(ValidationError):
        await tool(tools, "search_policy").ainvoke({"query": "test", "as_of": "yesterday"})


@pytest.mark.parametrize("name", ["search_policy", "read_budget_threshold"])
@pytest.mark.parametrize("status", ["denied", "unavailable"])
async def test_policy_opa_denial_and_degradation_do_not_load(unconfigured, name, status):
    tools = unconfigured
    args = {"query": POLICY_QUERY} if name == "search_policy" else {}
    entered = asyncio.Event()
    proceed = asyncio.Event()

    async def decide(request):
        assert json.loads(request.content)["input"] == {
            "user": {"id": "emp", "role": "employee", "tenant": "local"},
            "action": "policy.read",
            "resource": {"type": "policy"},
        }
        entered.set()
        await proceed.wait()
        if status == "unavailable":
            raise httpx.ReadTimeout("test timeout", request=request)
        return httpx.Response(200, json={"result": {"allow": False, "reason": "private reason"}})

    with respx.mock as router:
        opa = router.post(OPA + DEFAULT_DECISION_PATH).mock(side_effect=decide)
        read = tool(tools, name).ainvoke
        first = asyncio.create_task(read(args))
        await asyncio.wait_for(entered.wait(), timeout=3)
        other = asyncio.create_task(read(args))
        proceed.set()
        expected = {**EMPTY, "status": status}
        assert await asyncio.gather(first, other) == [expected, expected]
        assert await read(args) == expected
    assert opa.call_count == 1
    assert (tools.tool_call_count, tools.backend_call_count) == (3, 0)
    assert tools.opa_denials == [{"tool_name": name, "status": status}]
    assert tools.trace == [
        {"tool_name": name, "status": status, "deduplicated": cached}
        for cached in (False, True, True)
    ]
    assert not tools.facts and not tools.verified_chunks


async def test_cross_tenant_and_policy_input_rejected_before_io(unconfigured):
    tools = unconfigured
    with respx.mock as router:
        assert await tool(tools, "read_budget_threshold").ainvoke({"tenant": "other"}) == {
            **EMPTY,
            "status": "denied",
        }
        assert await tool(tools, "search_policy").ainvoke({"query": "password=example"}) == {
            **EMPTY,
            "status": "denied",
        }
        assert not router.calls
    assert not tools.facts and not tools.opa_denials
    assert (tools.tool_call_count, tools.backend_call_count) == (2, 0)


async def test_policy_scope_and_no_offline_fallback(unconfigured):
    tools = unconfigured
    read = tool(tools, "search_policy").ainvoke
    with respx.mock as router:
        opa = router.post(OPA + DEFAULT_DECISION_PATH).respond(json=ALLOW)
        assert await read({"query": POLICY_QUERY, "doc_keys": ["travel-expense"]}) == EMPTY
        for args in ({}, {"as_of": "2026-11-03"}):
            args = {"query": POLICY_QUERY, **args}
            expected = {**EMPTY, "status": "unavailable"}
            assert await read(args) == expected
            assert (
                await read({**args, "doc_keys": ["travel-expense", "procurement-seat"]}) == expected
            )
    assert opa.call_count == 3
    assert (tools.tool_call_count, tools.backend_call_count) == (5, 2)
    assert not tools.facts and not tools.verified_chunks


@pytest_asyncio.fixture
async def live(approval_connections, opa_server):
    """Only the isolated verification database, with real org and OPA services."""
    url = os.environ["DATABASE_URL"]
    assert "/caseflow_verify_" in url
    tenant = "readonly-" + uuid4().hex
    subjects = {
        name: PolicySubject(id=name, tenant=tenant, role=role)
        for name, role in (
            ("lead", "team_lead"),
            ("emp", "employee"),
            ("peer", "employee"),
            ("back_emp", "employee"),
            ("intern", "intern"),
            ("admin", "admin"),
        )
    }
    async with httpx.AsyncClient(trust_env=False) as supplier_client:
        policy = PolicyClient(opa_server)
        try:
            service = ApprovalService(
                url,
                policy,
                pool=approval_connections,
                approvers_provider=lambda: [subject.model_dump() for subject in subjects.values()],
            )
            await OrganizationService(MemoryService(service)).put(
                subjects["admin"],
                OrganizationWrite(
                    expected_version=0,
                    departments=[{"id": dep, "name": dep} for dep in ("front", "back")],
                    members=[
                        {"id": "lead", "department_id": "front", "is_lead": True},
                        {"id": "emp", "department_id": "front", "manager_id": "lead"},
                        {"id": "peer", "department_id": "front", "manager_id": "lead"},
                        {"id": "back_emp", "department_id": "back"},
                        {"id": "intern", "department_id": "front"},
                    ],
                ),
            )
            app = FastAPI()
            app.state.policy = policy
            app.state.opa_decision_url = opa_server + DEFAULT_DECISION_PATH
            app.state.supplier_client = supplier_client
            app.state.settings = Settings(
                _env_file=None,
                provider_service_identity="readonly-synthetic-service",
                mockcorp_url="http://supplier.test",
                auth_credentials=[
                    {
                        "token_sha256": hashlib.sha256(b"readonly-synthetic-service").hexdigest(),
                        "user_id": "svc:catalog",
                        "tenant": tenant,
                        "role": "system_executor",
                    }
                ],
            )
            yield app, service, subjects
        finally:
            await policy.aclose()


@pytest.mark.integration
async def test_catalog_single_flight_facts_and_no_supplier_writes(live):
    app, service, subjects = live
    tools = bundle(app, service, subjects["emp"])
    read = tool(tools, "read_catalog").ainvoke
    entered = asyncio.Event()
    release = asyncio.Event()
    ci_item = {
        "item_id": "ci-seat",
        "name": "CI Seat",
        "currency": "CNY",
        "unit_price_cents": 5500,
        "seats": 9,
    }

    async def catalog(request):
        assert request.headers["Authorization"] == "Bearer readonly-synthetic-service"
        entered.set()
        await release.wait()
        return httpx.Response(
            200,
            json={
                "items": [
                    {**ci_item, "vendor": "Fixture Co"},
                    {
                        **ci_item,
                        "item_id": "design-seat",
                        "name": "Design Seat",
                        "vendor": "Fixture Co",
                    },
                ]
            },
        )

    with respx.mock as router:
        router.post(app.state.opa_decision_url).pass_through()
        supplier = router.get(SUPPLIER).mock(side_effect=catalog)
        first = asyncio.create_task(read({"query": "CI-SEAT"}))
        await asyncio.wait_for(entered.wait(), timeout=10)
        second = asyncio.create_task(read({"query": "  ci-seat "}))
        release.set()
        one, two = await asyncio.gather(first, second)
        assert one == two
        assert one["status"] == "found" and one["items"] == [ci_item]
        assert len(one["source_ids"]) == 1
        fact = tools.facts[0]
        assert fact.source_id == one["source_ids"][0]
        assert fact.tool_name == "read_catalog"
        assert datetime.fromisoformat(fact.fetched_at).utcoffset() == UTC.utcoffset(None)
        assert json.loads(fact.canonical_args) == {"query": "ci-seat"}
        one["items"][0]["seats"] = 100
        fact.payload["seats"] = 100
        with pytest.raises(FrozenInstanceError):
            fact.source_id = "forged"
        assert fact.payload == ci_item
        assert await read({"query": "ci-seat"}) == two
        assert supplier.call_count == 1
        assert (tools.tool_call_count, tools.backend_call_count) == (3, 1)
        assert tools.allowed_item_ids == {"ci-seat"}
        assert [event["deduplicated"] for event in tools.trace] == [False, True, True]
        assert len(tools.facts) == 1 and json.loads(json.dumps(two)) == two

        next_turn = bundle(app, service, subjects["emp"])
        assert not next_turn.facts and next_turn.backend_call_count == 0
        assert (await tool(next_turn, "read_catalog").ainvoke({"query": "CI Seat"}))["items"] == [
            ci_item
        ]
        assert supplier.call_count == 2
        assert [
            (call.request.method, str(call.request.url))
            for call in router.calls
            if call.request.url.host == "supplier.test"
        ] == [
            ("GET", SUPPLIER),
            ("GET", SUPPLIER),
        ]


@pytest.mark.integration
async def test_procurement_denial_and_supplier_timeout_are_not_empty(live):
    app, service, subjects = live
    denied = bundle(app, service, subjects["intern"])
    with respx.mock as router:
        router.post(app.state.opa_decision_url).pass_through()
        supplier = router.get(SUPPLIER).mock(side_effect=httpx.ReadTimeout)
        for name in ("read_catalog", "read_authorized_people", "read_reusable_licenses"):
            assert await tool(denied, name).ainvoke({}) == {**EMPTY, "status": "denied"}
        assert not supplier.called
        assert denied.backend_call_count == 0 and not denied.facts
        allowed = bundle(app, service, subjects["emp"])
        read = tool(allowed, "read_catalog").ainvoke
        assert await read({}) == await read({"query": ""}) == {**EMPTY, "status": "unavailable"}
        assert supplier.call_count == 1
        assert not allowed.facts and not allowed.allowed_item_ids


@pytest.mark.integration
async def test_threshold_is_tenant_bound_and_versioned(live):
    app, service, subjects = live
    subject = subjects["emp"]
    tools = bundle(app, service, subject)
    read = tool(tools, "read_budget_threshold").ainvoke
    default = await read({})
    assert default["items"] == [
        {"threshold_cents": DEFAULT_THRESHOLD_CENTS, "policy_version": DEFAULT_POLICY_VERSION}
    ]
    assert await read({"tenant": subject.tenant}) == default
    assert await read({"tenant": "other"}) == {**EMPTY, "status": "denied"}
    assert (tools.tool_call_count, tools.backend_call_count) == (3, 1)
    async with service.connection() as conn:
        published = await publish_threshold(
            conn, subject.tenant, threshold_cents=12345, reason="isolated fixture", actor="test"
        )
    next_turn = bundle(app, service, subject)
    current = await tool(next_turn, "read_budget_threshold").ainvoke({})
    assert current["items"] == [
        {"threshold_cents": 12345, "policy_version": published["policy_version"]}
    ]


@pytest.mark.integration
async def test_policy_dates_and_corrupted_offsets(live):
    app, service, subjects = live
    tools = bundle(app, service, subjects["emp"])
    chunks, docs = corpus()
    async with PolicyStore(service.url) as store:
        app.state.policy_store = store
        await store.ingest(with_context_prefixes(list(chunks.values())), embed=False)
        read = tool(tools, "search_policy").ainvoke
        for extra, version in (({}, "2026.3"), ({"as_of": "2026-10-29"}, "2026.2")):
            found = await read({"query": POLICY_QUERY, **extra})
            assert found["status"] == "found"
            for item in found["items"]:
                assert set(item) == {
                    "chunk_id",
                    "version",
                    "citation",
                    "quote",
                    "char_start",
                    "char_end",
                }
                assert item["chunk_id"].startswith(f"procurement-seat@{version}#")
                assert item["version"] == version
                body = docs[f"procurement-seat@{version}"].body
                assert body[item["char_start"] : item["char_end"]] == item["quote"]
                assert tools.verified_chunks[item["chunk_id"]] == item
        assert len({fact.source_id for fact in tools.facts}) == len(tools.facts)
        async with service.connection() as conn:
            await conn.execute(
                "UPDATE policy_chunks SET char_start = char_start + 1 "
                "WHERE doc_key = 'procurement-seat'"
            )
        next_turn = bundle(app, service, subjects["emp"])
        for args in ({}, {"as_of": "2026-10-29"}):
            result = await tool(next_turn, "search_policy").ainvoke({"query": POLICY_QUERY, **args})
            assert result == {**EMPTY, "status": "unavailable"}
        assert not next_turn.facts and not next_turn.verified_chunks


@pytest.mark.integration
async def test_people_non_enumeration_and_authorized_employee_group(live):
    app, service, subjects = live
    tenant = subjects["lead"].tenant
    users = {person: {"active": True} for person in ("emp", "peer", "back_emp")}
    async with service.connection() as conn:
        await conn.execute(
            "INSERT INTO mockcorp_state (tenant,state) VALUES (%s,%s)",
            (tenant, Jsonb({"users": users})),
        )
        for person in users:
            dept = "back" if person == "back_emp" else "front"
            await conn.execute(
                "INSERT INTO mockcorp_accounts "
                "(tenant,system,external_id,department_id,identity_user_id,data,version) "
                "VALUES (%s,'money',%s,%s,%s,%s,1)",
                (tenant, person, dept, person, Jsonb({"kind": "personnel", "protected": False})),
            )
            await conn.execute(
                "INSERT INTO asset_account_links "
                "(tenant,system,external_id,person_id,status,version) "
                "VALUES (%s,'money',%s,%s,'confirmed',1)",
                (tenant, person, person),
            )
    tools = bundle(app, service, subjects["lead"])
    people = tool(tools, "read_authorized_people").ainvoke
    assert await people({"query": "unknown"}) == await people({"query": "back_emp"}) == EMPTY
    assert tools.trace[0] == tools.trace[1] and not tools.facts
    assert (await people({"query": "PEER"}))["items"] == [{"id": "peer", "display_name": None}]
    group = await people({"query": "本部门两位员工"})
    assert group["items"] == [{"id": person, "display_name": None} for person in ("emp", "peer")]
    assert tools.allowed_recipients == {"emp", "peer"}
    member = bundle(app, service, subjects["emp"])
    assert await tool(member, "read_authorized_people").ainvoke(
        {"query": "department_employees"}
    ) == {**EMPTY, "status": "incomplete"}
    assert not member.facts and not member.allowed_recipients


@pytest.mark.integration
async def test_stock_only_returns_own_department_aggregates_and_preserves_unknown(live):
    app, service, subjects = live
    subject = subjects["lead"]
    now = datetime.now(UTC).isoformat()
    orders = {
        name: {"id": name, "item": "ci-seat", "quantity": seats, "purchased_at": now}
        for name, seats in (("front-1", 2), ("front-2", 3), ("back-1", 99))
    }
    statement = (
        "INSERT INTO mockcorp_asset_metadata "
        "(tenant,system,resource_type,resource_id,department_id,data,version) "
        "VALUES (%s,'money','license',%s,%s,%s,1)"
    )
    data = Jsonb({"subscription_status": "active", "currency": "CNY"})
    async with service.connection() as conn:
        await conn.execute(
            "INSERT INTO mockcorp_state (tenant,state) VALUES (%s,%s)",
            (subject.tenant, Jsonb({"seats": {}, "orders": orders})),
        )
        for name in orders:
            await conn.execute(statement, (subject.tenant, name, name.split("-")[0], data))
    tools = bundle(app, service, subject)
    read = tool(tools, "read_reusable_licenses").ainvoke
    assert subject.department_id is None
    assert (await read({}))["items"] == [
        {"department_id": "front", "item_id": "ci-seat", "available": 5}
    ]
    assert (await read({"item_id": "design-seat"}))["items"] == [
        {"department_id": "front", "item_id": "design-seat", "available": 0}
    ]
    assert [fact.payload for fact in tools.facts] == [
        {"department_id": "front", "item_id": "ci-seat", "available": 5},
        {"department_id": "front", "item_id": "design-seat", "available": 0},
    ]
    assert tools.allowed_item_ids == {"ci-seat"}
    async with service.connection() as conn:
        await conn.execute(statement, (subject.tenant, "unknown-stock", "front", data))
    next_turn = bundle(app, service, subject)
    assert await tool(next_turn, "read_reusable_licenses").ainvoke({"item_id": "ci-seat"}) == {
        **EMPTY,
        "status": "incomplete",
    }
    assert not next_turn.facts and not next_turn.allowed_item_ids
