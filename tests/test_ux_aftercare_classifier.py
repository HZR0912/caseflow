"""Offline coverage for the submitted-procurement aftercare classifier."""

import json
from contextlib import nullcontext
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from core.assistant import aftercare_classifier as aftercare
from core.assistant.model import Reply
from pydantic import SecretStr


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "当前绑给林澈的那个名额得给周宁接着用，能替我办个持有人变更吗？",
            "绑给 名额 给 接着用 ， 持有人 变更 ？",
        ),
        (
            "当前绑定的使用人和领用人：更名、过户、接手、接替、转移，员工编号 E12345。",
            "绑定 使用人 领用人 更名 过户 接手 接替 转移 ， 。",
        ),
        ("之前多买的一套不需要了，能退钱吗？", "之前 多买 一套 不需要了 ， 退钱 ？"),
        ("能不能改绑？", "能不能 改绑 ？"),
        ("既要给周宁改绑，又要退款。", "给 改绑 ， 退款 。"),
    ],
    ids=["colloquial-rebind", "other-rebind-terms", "refund", "negation-cue", "mixed"],
)
def test_model_context_keeps_only_allowlisted_terms(text, expected):
    assert aftercare.model_context(text) == {"scene": "submitted_procurement", "text": expected}


@pytest.fixture
def provider():
    return SimpleNamespace(
        name="fixture",
        model="gpt-6.2-sol",
        base_url="https://model.invalid/v1",
        api_key=SecretStr("synthetic-only"),
        timeout_s=30,
        input_usd_per_million=1,
        output_usd_per_million=2,
    )


@pytest.mark.parametrize(
    ("output_tokens", "intent", "reason"),
    [
        (119, "seat_rebind", None),
        (aftercare.MAX_OUTPUT, "seat_rebind", None),
        (aftercare.MAX_OUTPUT + 1, None, "usage_unverifiable"),
    ],
)
async def test_paid_output_token_limit(provider, output_tokens, intent, reason):
    requests = []

    def chat(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": '{"schema_version":1,"intent":"seat_rebind"}'},
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": output_tokens},
            },
        )

    context = aftercare.model_context("之前买的许可可以转给其他人用吗？")
    settings = SimpleNamespace(planning_providers=[provider])
    async with httpx.AsyncClient(transport=httpx.MockTransport(chat), trust_env=False) as client:
        model = aftercare.AftercareClassifier(settings, client)
        _, input_bound = model.envelope(context)
        amount = model.reservation(context)
        assert amount == Decimal(input_bound + 2 * 512) / 1_000_000
        # Isolate the output ceiling from the cost cap.
        assert model.cost(Reply("", 100, output_tokens)) < amount
        result = await aftercare.classify(model, context, amount)

    assert len(requests) == 1
    assert requests[0]["max_tokens"] == aftercare.MAX_OUTPUT == 512
    assert result.attempted
    assert (result.intent, result.reason) == (intent, reason)


@pytest.mark.parametrize(
    ("provider_timeout", "deadline"), [(None, 14), (5, 14), (30, 32), (90, 62)]
)
async def test_bounded_provider_timeout(monkeypatch, provider_timeout, deadline):
    deadlines = []

    def timeout(delay):
        deadlines.append(delay)
        return nullcontext()

    async def complete(context):
        return Reply('{"schema_version":1,"intent":"seat_rebind"}', finish_reason="stop")

    model = SimpleNamespace(paid=False, complete=complete)
    if provider_timeout is not None:
        model.provider = SimpleNamespace(timeout_s=provider_timeout)
    monkeypatch.setattr(aftercare, "asyncio", SimpleNamespace(timeout=timeout))

    result = await aftercare.classify(model, {}, Decimal(0))

    assert result.intent == "seat_rebind"
    assert deadlines == [deadline]


async def test_provider_read_timeout_is_classification_failure(monkeypatch, provider):
    deadlines = []
    read_timeouts = []

    def timeout(delay):
        deadlines.append(delay)
        return nullcontext()

    def chat(request):
        read_timeouts.append(request.extensions["timeout"]["read"])
        raise httpx.ReadTimeout("simulated provider read timeout", request=request)

    monkeypatch.setattr(aftercare, "asyncio", SimpleNamespace(timeout=timeout))
    settings = SimpleNamespace(planning_providers=[provider])
    async with httpx.AsyncClient(transport=httpx.MockTransport(chat), trust_env=False) as client:
        model = aftercare.AftercareClassifier(settings, client)
        result = await aftercare.classify(model, {}, model.reservation({}))

    assert read_timeouts == [provider.timeout_s]
    assert deadlines == [provider.timeout_s + 2]
    assert result.attempted
    assert (result.intent, result.reason) == (None, "provider_failure")
