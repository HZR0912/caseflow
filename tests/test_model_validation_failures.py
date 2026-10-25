"""Controlled fault/output injection; these tests never contact real model providers."""

from __future__ import annotations

import asyncio
import json
from datetime import date

import httpx
import pytest
from apps.api.settings import PlanningProvider
from core.graph.onboarding import OnboardingFacts, PlanningRequest, RuleInterpreter
from core.graph.providers import FallbackInterpreter

TODAY = date(2026, 10, 25)
TEXT = (
    "下周一来 3 个实习生，做前端的，权限给到 12 月底。"
    "张三(zhangsan)、李四(lisi)、王五(wangwu)。"
    "邮箱域 example.com，仓库 r_frontend，项目 p_onboard，权限 read。"
)
FAULTS = [
    "read_timeout",
    "connect_timeout",
    "connection_error",
    "http_401",
    "http_429",
    "http_500",
    "non_json_response",
    "missing_choices",
    "empty_choices",
    "missing_message",
    "missing_content",
    "null_content",
    "list_content",
    "object_content",
    "number_content",
    "non_json_content",
    "schema_violation",
]


def providers():
    return [
        PlanningProvider(
            name=name,
            base_url=f"https://{name}.invalid/v1",
            model="controlled-test-model",
            api_key="fake-test-key",
            timeout_s=0.25,
        )
        for name in ("primary", "secondary")
    ]


def completion_response(content):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def inject_fault(request, fault):
    exceptions = {
        "read_timeout": httpx.ReadTimeout,
        "connect_timeout": httpx.ConnectTimeout,
        "connection_error": httpx.ConnectError,
    }
    if fault in exceptions:
        raise exceptions[fault]("controlled test fault", request=request)
    if fault.startswith("http_"):
        return httpx.Response(int(fault.removeprefix("http_")), json={"error": "test fault"})
    if fault == "non_json_response":
        return httpx.Response(200, text="<html>controlled upstream failure</html>")
    bodies = {
        "missing_choices": {"error": "missing completion"},
        "empty_choices": {"choices": []},
        "missing_message": {"choices": [{}]},
        "missing_content": {"choices": [{"message": {}}]},
    }
    if fault in bodies:
        return httpx.Response(200, json=bodies[fault])
    contents = {
        "null_content": None,
        "list_content": [{"type": "text", "text": "{}"}],
        "object_content": {"role": "前端"},
        "number_content": 42,
        "non_json_content": "This is not a JSON facts object.",
        "schema_violation": '{"permission":"superuser","quantity":11}',
    }
    return completion_response(contents[fault])


@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("secondary_succeeds", [False, True], ids=["all_fail", "second_ok"])
async def test_controlled_provider_faults_preserve_facts_and_follow_provider_order(
    fault, secondary_succeeds
):
    request = PlanningRequest(text=TEXT, today=TODAY)
    baseline = await RuleInterpreter().understand(request)
    calls = []

    def respond(http_request):
        calls.append(http_request)
        if secondary_succeeds and http_request.url.host == "secondary.invalid":
            return completion_response('{"role":"前端"}')
        return inject_fault(http_request, fault)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        interpreter = FallbackInterpreter(providers(), client)
        result = await interpreter.understand(request)

    assert result == baseline
    assert interpreter.name == ("secondary" if secondary_succeeds else "rules_fallback")
    assert [call.url.host for call in calls] == ["primary.invalid", "secondary.invalid"]
    assert all(call.url.path == "/v1/chat/completions" for call in calls)
    assert all(call.extensions["timeout"]["read"] == 0.25 for call in calls)
    for call in calls:
        prompt = json.loads(call.content)["messages"][1]["content"]
        assert "张三" not in prompt and "zhangsan" not in prompt
        assert "[PERSON_1]" in prompt


@pytest.mark.parametrize(
    "untrusted",
    [
        {"employees": [{"name": "捏造员工", "username": "invented"}]},
        {"tenant": "other-company"},
        {"subject": {"id": "attacker", "role": "admin"}},
        {"authorized": True},
        {"tool": "identity.create_user"},
        {"steps": [{"operation": "money.create_order"}]},
        {"dry_run": False},
    ],
    ids=["invented_employee", "tenant", "subject", "authorization", "tool", "dag", "execute"],
)
async def test_controlled_untrusted_model_fields_reject_entire_candidate(untrusted):
    request = PlanningRequest(text=TEXT + " 部门代码 engineering。", today=TODAY)
    baseline = await RuleInterpreter().understand(request)
    candidate = json.dumps({"department_id": "engineering", **untrusted}, ensure_ascii=False)
    calls = []

    def respond(http_request):
        calls.append(http_request.url.host)
        return completion_response(candidate)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        interpreter = FallbackInterpreter(providers(), client)
        result = await interpreter.understand(request)

    assert result == baseline
    assert result.department_id is None
    assert interpreter.name == "rules_fallback"
    assert calls == ["primary.invalid", "secondary.invalid"]


async def test_controlled_model_cannot_override_explicit_facts_even_when_candidate_is_in_text():
    confirmed = OnboardingFacts(
        quantity=2,
        role="后端",
        start_date=date(2026, 11, 2),
        end_date=date(2027, 1, 31),
        email_domain="confirmed.example.com",
        repo_id="confirmed_repo",
        project_id="confirmed_project",
        permission="read",
        department_id="confirmed_department",
        paid_item="confirmed-seat",
        unit_price_cents=200,
        assignment_ticket_ids=["confirmed-ticket"],
    )
    previous = {
        "quantity": 3,
        "role": "前端",
        "start_date": "2026-10-26",
        "end_date": "2026-12-31",
        "email_domain": "example.com",
        "repo_id": "r_frontend",
        "project_id": "p_onboard",
        "permission": "admin",
        "department_id": "old_department",
        "paid_item": "old-seat",
        "unit_price_cents": 100,
        "assignment_ticket_ids": ["old-ticket"],
    }
    # Every competing value occurs in the text, so grounding alone cannot protect these facts.
    request = PlanningRequest(
        text=TEXT + " 已作废的旧记录：" + str(previous), today=TODAY, facts=confirmed
    )
    baseline = await RuleInterpreter().understand(request)
    calls = []

    def respond(http_request):
        calls.append(http_request.url.host)
        return completion_response(json.dumps(previous, ensure_ascii=False))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        interpreter = FallbackInterpreter(providers(), client)
        result = await interpreter.understand(request)

    assert result == baseline
    # An omitted/default empty list cannot erase the parsed roster.
    assert len(result.employees) == 3
    assert result.permission == "read"
    # A valid candidate counts as a provider response even when no candidate fields are adopted.
    assert interpreter.name == "primary"
    assert calls == ["primary.invalid"]


async def test_controlled_ungrounded_values_are_ignored_without_marking_provider_failure():
    request = PlanningRequest(text="请准备入职，资料稍后补充。", today=TODAY)
    baseline = await RuleInterpreter().understand(request)
    content = json.dumps(
        {
            "permission": "admin",
            "department_id": "invented_department",
            "repo_id": "invented_repo",
            "quantity": 10,
            "paid_item": "invented-seat",
            "unit_price_cents": 99999,
        }
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: completion_response(content))
    ) as client:
        interpreter = FallbackInterpreter(providers(), client)
        result = await interpreter.understand(request)

    assert result == baseline
    assert result.questions()
    assert interpreter.name == "primary"


async def test_controlled_model_can_fill_a_grounded_missing_fact():
    request = PlanningRequest(text=TEXT + " 部门代码 engineering。", today=TODAY)
    baseline = await RuleInterpreter().understand(request)
    assert baseline.department_id is None
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: completion_response('{"department_id":"engineering"}')
        )
    ) as client:
        interpreter = FallbackInterpreter(providers(), client)
        result = await interpreter.understand(request)

    assert result == baseline.model_copy(update={"department_id": "engineering"})
    assert interpreter.name == "primary"


async def test_no_configured_provider_uses_rules_without_http():
    def unexpected_call(request):
        pytest.fail("Rules-only planning must not contact a provider")

    request = PlanningRequest(text=TEXT, today=TODAY)
    baseline = await RuleInterpreter().understand(request)
    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected_call)) as client:
        interpreter = FallbackInterpreter([], client)
        result = await interpreter.understand(request)

    assert result == baseline
    assert interpreter.name == "rules"


async def test_provider_label_resets_after_previous_success_and_later_failure():
    failing = False

    def respond(request):
        if failing:
            return httpx.Response(500, json={"error": "controlled test failure"})
        return completion_response("{}")

    request = PlanningRequest(text=TEXT, today=TODAY)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        interpreter = FallbackInterpreter(providers(), client)
        first = await interpreter.understand(request)
        assert interpreter.name == "primary"
        failing = True
        second = await interpreter.understand(request)

    assert first == second
    assert interpreter.name == "rules_fallback"


async def test_real_local_slow_http_response_triggers_httpx_read_timeout():
    """Exercise an actual local socket timeout; no provider or paid API is contacted."""
    received = asyncio.Event()
    release = asyncio.Event()
    handlers = set()
    actual_timeouts = []

    async def delayed_response(reader, writer):
        handler = asyncio.current_task()
        handlers.add(handler)
        try:
            await reader.readuntil(b"\r\n\r\n")
            received.set()
            await release.wait()
        finally:
            writer.close()
            await writer.wait_closed()
            handlers.discard(handler)

    class RecordingClient(httpx.AsyncClient):
        async def post(self, *args, **kwargs):
            try:
                return await super().post(*args, **kwargs)
            except httpx.ReadTimeout as exc:
                actual_timeouts.append(exc)
                raise

    server = await asyncio.start_server(delayed_response, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    provider = PlanningProvider(
        name="local-slow",
        base_url=f"http://127.0.0.1:{port}",
        model="controlled-test-model",
        api_key="fake-test-key",
        timeout_s=0.05,
    )
    request = PlanningRequest(text=TEXT, today=TODAY)
    baseline = await RuleInterpreter().understand(request)
    try:
        async with RecordingClient(trust_env=False) as client:
            interpreter = FallbackInterpreter([provider], client)
            result = await interpreter.understand(request)
    finally:
        release.set()
        server.close()
        await server.wait_closed()
        await asyncio.gather(*handlers)

    assert received.is_set()
    assert len(actual_timeouts) == 1
    assert result == baseline
    assert interpreter.name == "rules_fallback"
