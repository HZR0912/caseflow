"""Thinking preference wire and metering checks; no external provider."""

import asyncio
import json
from decimal import ROUND_UP, Decimal
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from apps.api.assistant import RoutingInput
from core.assistant import aftercare_classifier as aftercare
from core.assistant.contracts import ConversationCreate, ProcurementIntake, Turn
from core.assistant.followup import ExplainInput
from core.assistant.followup_model import FollowupModel
from core.assistant.model import ConfiguredModel
from core.assistant.procurement_interpreter import (
    ProcurementInterpreter,
    ProcurementInterpreterModel,
)
from core.assistant.protocol import RunInput
from core.assistant.routing import RoutingModel
from core.graph.investigation_subgraph import _Bridge, _ModelStop
from pydantic import SecretStr, ValidationError

PROVIDERS = [
    (
        "DeEpSeEk",
        "deepseek-flash",
        {"thinking": {"type": "disabled"}},
        {"thinking": {"type": "enabled"}},
    ),
    ("fixture", "gpt-6.2-sol", {"reasoning_effort": "low"}, {"reasoning_effort": "high"}),
    ("fixture", "qwen-plus", {"enable_thinking": False}, {"enable_thinking": True}),
    ("fixture", "Qwen-plus", {}, {}),
]

# Full HTTP body SHA-256 and USD reservation for {"text": "采购需求"}.
# Captured with MockTransport after restoring the pre-change provider branches from the
# initial worktree reads (not HEAD). Adapter metering uses spaced JSON + 1024; bridge
# metering uses the compact wire + 1024 and the original literal 450-token allowance.
LEGACY_PROVIDER_ORDER = ("deepseek-flash", "gpt-6.2-sol", "qwen-plus", "Qwen-plus")
LEGACY_FAST = {
    "ConfiguredModel": (
        ("a09c486cb1f5409b185d0c8614a88e74b3bb35e8edb0b91092511093b98e5114", "0.01086620"),
        ("cddbfcf0f5a958336e3b276928d17e833911fb574a1b4fe51d343f6c0612bfc2", "0.01085920"),
        ("60c54f103acd7d53ecb5a7cff47da3e9f591e8831895ea162967101581f4552a", "0.01085710"),
        ("3a05b2ec8cf0a490ceebbde60ea40aab4bf7159e46765b223be640a8081cf5c1", "0.01083890"),
    ),
    "RoutingModel": (
        ("dfa5f3fbb49087ebbddee2e0fe7af372705d48ef445f2858499fea1b8ec8c793", "0.00393340"),
        ("c61031de760570eebf58a671ad8cacc63345a8c95ced79b6e59a392013c188e4", "0.00392640"),
        ("5f7828ffd5b399f52b0a642c6348755a2a32bc3d9689764d737a67c78ded7805", "0.00392430"),
        ("f0ff16d5e37b5f45e2cd6271136e293005fff07e2b055178ca53c6f5e4ad173a", "0.00390610"),
    ),
    "FollowupModel": (
        ("12bc7c74f10504be1813817839a15ddff9e3c57f022faeae79a4db9c5cafad37", "0.00460540"),
        ("a41f6a2b35bec388f45ac9920747ae4a00b9a4517d1d3780474ff24ab613e33f", "0.00459840"),
        ("3ad3c665540fdb09b691da5fc3308f94b6e606653a80e4ba45a4216b87e9e9e9", "0.00459630"),
        ("54c8372f3bc1f6c1c608a8c70e1e9cfbc8b913ebe3b66bd2df4fba709860ab81", "0.00457810"),
    ),
    "ProcurementInterpreterModel": (
        ("fb1830b69d9e76c71671ad801856238ab006633de31f3911c55846c3201c82d6", "0.00529380"),
        ("b92557e4eb61b3cf3edb5110b984d252cd24da6ff1549463bbf9401f5c861843", "0.00528680"),
        ("adf27cad3bae7670306ab36849360418f4074564939b2f3abb350c1aeb4b31ce", "0.00528470"),
        ("b64c5591fd5afca2f29f19f2777ec6b01a535ec2b85c710f1d1c2d99c53337f2", "0.00526650"),
    ),
    "AftercareClassifier": (
        ("57b179f5f5bbdb2b9b7eee40c02a887e7d51878ec1d11ffffc8767929428a2f3", "0.00262730"),
        ("8bd1a9ad0176bb69485f2ea6995bd76f43e5b2c20d4e7bf3b34ccf78f0e15d54", "0.00262030"),
        ("d7ecb8fc4d07ae833b826c404c8d8ed77958ed8e38b33faaa5f20440205e6af1", "0.00261820"),
        ("dc00134c18eb051d4d5a611826a2c6ace2882f6cd4dddff1c79af276f5cfc95a", "0.00260000"),
    ),
    "bridge_tool": (
        ("8f6386f2d01f7b5838f7d202c56192e3b2ae89c5146baa128a90a4e2b2955cd7", "0.00289280"),
        ("913deeee2526a1e9f531a6a479ce5a25b5fe11f2a968d2c4d6bca978a5399236", "0.00286900"),
        ("2fb131167ac903e01e7123d110d2c0cb6444471f62dbccab2c67a668d17ddcd7", "0.00286760"),
        ("21096d23d73bbb6002845d614cdc6b11364863aad70dac1b076b30139c4bf105", "0.00286760"),
    ),
    "bridge_emit": (
        ("2322cc73117c0a261031cd1987d3be324d80653de871a0be77dc9a78a467a140", "0.00390500"),
        ("84bbe343975939791d6fea56c56b84532aedc0d1d7a862924658ca6ed631377b", "0.00388120"),
        ("12d9ff21f7540dfadc455d149170c2bc1db28b7ecd9d58e7fdf1002368293113", "0.00387980"),
        ("29ba150154dfd573d9e13065b4487ba43d407acc37d684b292cbc10ca4d01d5b", "0.00387980"),
    ),
}


def settings_for(name="fixture", model="qwen-plus", **overrides):
    provider = SimpleNamespace(
        name=name,
        model=model,
        api_key=SecretStr("fake"),
        base_url="https://model.invalid/v1",
        input_usd_per_million=0.7,
        output_usd_per_million=2.3,
        timeout_s=4,
    )
    return SimpleNamespace(
        **{
            "planning_providers": [provider],
            "assistant_model_enabled": True,
            "assistant_round_usd": 0.1,
            "assistant_budget_unlimited": True,
            "assistant_budget_id": "",
            "assistant_budget_usd": 0,
            **overrides,
        }
    )


def response(content, outgoing=100, incoming=120, finish="stop", *, tool_calls=None):
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "finish_reason": finish,
                    "message": {
                        "content": json.dumps(content) if content is not None else None,
                        "reasoning_content": "never return or send this text",
                        "tool_calls": tool_calls,
                    },
                }
            ],
            "usage": {"prompt_tokens": incoming, "completion_tokens": outgoing},
        },
    )


def wire(body, *, compact=True):
    return json.dumps(body, ensure_ascii=False, separators=(",", ":") if compact else None).encode()


def reservation(body, *, compact=False):
    value = (len(wire(body, compact=compact)) + 1024) * Decimal("0.7")
    value += body["max_tokens"] * Decimal("2.3")
    return (value / 1_000_000).quantize(Decimal("0.00000001"), rounding=ROUND_UP)


@pytest.mark.parametrize(
    ("contract", "payload"),
    [
        (RoutingInput, {"text": "test"}),
        (ProcurementIntake, {"content": "test"}),
        (Turn, {"content": "test", "turn_key": str(uuid4()), "expected_version": 0}),
        (RunInput, {"turn_key": str(uuid4()), "expected_version": 1}),
        (ExplainInput, {"fact_version": "0" * 64}),
    ],
)
def test_only_deep_is_serialized(contract, payload):
    baseline = contract.model_validate(payload).model_dump(mode="json", exclude_unset=False)
    for mode in [None, "fast", "deep"]:
        actual = contract.model_validate({**payload, "thinking_mode": mode})
        expected = {**baseline, "thinking_mode": "deep"} if mode == "deep" else baseline
        assert actual.model_dump(mode="json", exclude_unset=False) == expected
    for invalid in [True, "DEEP", "high", 1]:
        with pytest.raises(ValidationError):
            contract.model_validate({**payload, "thinking_mode": invalid})


def test_preference_only_nests_on_create():
    with pytest.raises(ValidationError):
        ConversationCreate(business_type="procurement", thinking_mode="deep")
    value = ConversationCreate(
        business_type="procurement",
        procurement_intake={
            "content": "test",
            "thinking_mode": "deep",
        },
    )
    assert value.model_dump()["procurement_intake"]["thinking_mode"] == "deep"


@pytest.mark.parametrize(("name", "identifier", "fast", "deep"), PROVIDERS)
@pytest.mark.parametrize(
    ("adapter", "fast_cap"),
    [
        (ConfiguredModel, 900),
        (RoutingModel, 900),
        (FollowupModel, 900),
        (ProcurementInterpreterModel, 450),
        (aftercare.AftercareClassifier, 512),
    ],
)
async def test_envelopes_wire_budget_and_concurrent_mode_isolation(
    name,
    identifier,
    fast,
    deep,
    adapter,
    fast_cap,
):
    requests = []
    all_entered = asyncio.Event()

    async def send(request):
        requests.append(request.content)
        if len(requests) == 3:
            all_entered.set()
        await all_entered.wait()
        return response({})

    async with httpx.AsyncClient(transport=httpx.MockTransport(send), trust_env=False) as client:
        base = adapter(settings_for(name, identifier), client)
        models = [base, base.for_mode("fast"), base.for_mode("deep")]
        assert all(m.client is client and m.provider is base.provider for m in models)
        assert len({id(m) for m in models}) == 3
        context = {"text": "采购需求"}
        bodies = [m.envelope(context)[0] for m in models]
        messages = bodies[0]["messages"]
        expected_fast = {
            "model": identifier,
            "temperature": 0,
            "max_tokens": fast_cap,
            "response_format": {"type": "json_object"},
            "messages": messages,
            **fast,
        }
        expected_deep = {
            **expected_fast,
            "max_tokens": 2048 if deep else fast_cap,
            **deep,
        }
        expected_bodies = [expected_fast, expected_fast, expected_deep]
        assert bodies == expected_bodies
        amounts = [m.reservation(context) for m in models]
        assert amounts == [reservation(body) for body in expected_bodies]
        legacy_sha, legacy_usd = LEGACY_FAST[adapter.__name__][
            LEGACY_PROVIDER_ORDER.index(identifier)
        ]
        assert amounts[:2] == [Decimal(legacy_usd)] * 2
        replies = await asyncio.wait_for(asyncio.gather(*(m.complete(context) for m in models)), 5)
        assert sorted(requests) == sorted(wire(body) for body in expected_bodies)
        assert sum(sha256(payload).hexdigest() == legacy_sha for payload in requests) >= 2
        assert all(reply.content == "{}" for reply in replies)
        assert base.thinking_mode == "fast"


@pytest.mark.parametrize(("name", "identifier", "fast", "deep"), PROVIDERS)
@pytest.mark.parametrize("emit", [False, True], ids=["tool", "emit"])
async def test_bridge_keeps_legacy_fast_wire_and_meters_actual_bytes(
    name, identifier, fast, deep, emit
):
    requests = []
    tools = [{"type": "function", "function": {"name": "read_catalog"}}]
    bundle = SimpleNamespace(tool_schemas=lambda: tools)
    legacy_sha, legacy_usd = LEGACY_FAST["bridge_emit" if emit else "bridge_tool"][
        LEGACY_PROVIDER_ORDER.index(identifier)
    ]

    def send(request):
        requests.append(request.content)
        return response({}, outgoing=513 if len(requests) == 3 and deep else 100)

    async with httpx.AsyncClient(transport=httpx.MockTransport(send), trust_env=False) as client:
        base = ConfiguredModel(settings_for(name, identifier), client)
        for index, model in enumerate([base, base.for_mode("fast"), base.for_mode("deep")]):
            bridge = _Bridge(model, None, 1, asyncio.get_running_loop().time() + 3)
            args = ([], {"text": "采购需求"}, bundle)
            body = bridge._body(*args, emit=emit)
            expected = {
                "model": identifier,
                "temperature": 0,
                "max_tokens": 450,
                "messages": body["messages"],
                **(
                    {"response_format": {"type": "json_object"}}
                    if emit
                    else {
                        "tools": tools,
                        "tool_choice": "auto",
                    }
                ),
            }
            expected.update(
                deep if index == 2 else {k: v for k, v in fast.items() if k == "thinking"}
            )
            if index == 2 and deep:
                expected["max_tokens"] = 2048
            assert body == expected
            message = await bridge.complete(*args, emit=emit)
            assert set(message) == {"content", "tool_calls"}
            assert requests[-1] == wire(expected)
            assert bridge.reserved == reservation(expected, compact=True)
            if index < 2:
                assert sha256(requests[-1]).hexdigest() == legacy_sha
                assert bridge.reserved == Decimal(legacy_usd)
    assert requests[0] == requests[1]


@pytest.mark.parametrize(
    ("deep", "tokens", "finish", "incoming", "accepted"),
    [
        (False, 513, "stop", 120, False),
        (True, 513, "stop", 120, True),
        (True, 2049, "stop", 120, False),
        (True, 0, "stop", 120, False),
        (True, 20, "length", 120, False),
        (True, 20, "stop", None, False),
        (True, 20, "stop", 100000, False),
    ],
)
async def test_aftercare_uses_effective_paid_usage_limit(deep, tokens, finish, incoming, accepted):
    def send(_):
        return response({"schema_version": 1, "intent": "seat_rebind"}, tokens, incoming, finish)

    async with httpx.AsyncClient(transport=httpx.MockTransport(send), trust_env=False) as client:
        model = aftercare.AftercareClassifier(settings_for(), client).for_mode(
            "deep" if deep else None
        )
        context = aftercare.model_context("接着用这个席位")
        outcome = await aftercare.classify(model, context, model.reservation(context))
        assert (outcome.intent == "seat_rebind") is accepted
        if not accepted:
            assert outcome.reason == (
                "incomplete_finish" if finish == "length" else "usage_unverifiable"
            )


@pytest.mark.parametrize(
    ("tokens", "finish", "incoming", "accepted"),
    [
        (513, "stop", 120, True),
        (2049, "stop", 120, False),
        (100, "length", 120, False),
        (100, "stop", None, False),
        (100, "stop", 100000, False),
        (0, "stop", 120, False),
    ],
)
async def test_new_deep_usage_gate_in_interpreter_and_bridge(tokens, finish, incoming, accepted):
    calls = []

    def send(request):
        calls.append(request)
        return response(
            {"schema_version": 2, "ops": [{"op": "clarify_needed"}]}, tokens, incoming, finish
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(send), trust_env=False) as client:
        settings = settings_for()
        model = ProcurementInterpreterModel(settings, client).for_mode("deep")
        interpreter = ProcurementInterpreter(model, None, settings)
        proposal = await interpreter.interpret("需要为集成回归准备持续集成工具", catalog=[])
        assert (proposal is not None) is accepted
        if not accepted:
            assert interpreter.last_error_kind == "model"
        bridge = _Bridge(model, None, 1, asyncio.get_running_loop().time() + 3)
        if accepted:
            assert (await bridge.complete([], {}, None, emit=True))["content"]
        else:
            with pytest.raises(_ModelStop) as err:
                await bridge.complete([], {}, None, emit=True)
            assert err.value.code == "invalid_model_response"
    assert len(calls) == 2  # Neither failed response starts an unmetered retry.


async def test_deep_interpreter_and_graph_do_not_send_when_round_budget_is_short():
    def unreachable(_):
        pytest.fail("no HTTP call is allowed without a reservation")

    async with httpx.AsyncClient(transport=httpx.MockTransport(unreachable)) as client:
        settings = settings_for(assistant_round_usd=0.000001)
        model = ProcurementInterpreterModel(settings, client).for_mode("deep")
        interpreter = ProcurementInterpreter(model, None, settings)
        assert await interpreter.interpret("需要为集成回归准备持续集成工具", catalog=[]) is None
        assert interpreter.last_error_kind == "budget"
        bridge = _Bridge(model, None, 1, asyncio.get_running_loop().time() + 3)
        with pytest.raises(_ModelStop) as err:
            await bridge.complete([], {}, None, emit=True)
        assert (err.value.code, err.value.budget, bridge.calls) == ("round_usd", True, 0)
