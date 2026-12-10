"""Unit tests for the procurement natural-language interpreter (zero external API calls)."""

from __future__ import annotations

import json
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
import respx
from apps.api.settings import PlanningProvider, Settings
from core.assistant.model import ConfiguredModel, Reply
from core.assistant.procurement_dialogue import resolve_interpreted_recipients
from core.assistant.procurement_interpreter import (
    COMPACT_TURN_PROPOSAL_SPEC,
    MAX_INPUT_BYTES,
    TURN_PROPOSAL_EXAMPLES,
    AddLineOp,
    AskInquiryOp,
    ConversationalOp,
    IntakeCache,
    ProcurementInterpretation,
    ProcurementInterpreter,
    ProcurementInterpreterModel,
    SetDraftMetaOp,
    TurnProposal,
    UpdateLineOp,
    build_interpreter_context,
    interpretation_to_turn_proposal,
    is_affirmative_only,
    is_short_chitchat,
    to_strict_json_schema,
)
from core.errors import ApprovalError
from core.graph.contracts import ResourceVersionBinding
from pydantic import SecretStr, ValidationError


class FakeInterpreterModel:
    paid = False
    mode = "test_model"
    name = "fake"
    model = "fake-json"

    def __init__(self, responses):
        self.responses = list(responses)
        self.contexts = []

    def readiness(self):
        return None

    async def complete(self, context):
        self.contexts.append(context)
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, Reply):
            return item
        return Reply(
            item if isinstance(item, str) else json.dumps(item, ensure_ascii=False),
            80,
            25,
            "stop",
        )


def _provider(name="deepseek", model="deepseek-flash", *, timeout_s=15):
    return PlanningProvider(
        name=name,
        model=model,
        base_url="https://model.invalid/v1",
        api_key=SecretStr("synthetic-not-a-secret"),
        timeout_s=timeout_s,
        input_usd_per_million=0.5,
        output_usd_per_million=1.5,
    )


def _settings(providers=None, **overrides):
    values = {
        "assistant_model_enabled": True,
        "assistant_budget_id": "unit-test-budget",
        "assistant_budget_usd": 0.5,
        "assistant_round_usd": 0.05,
        "planning_providers": providers if providers is not None else [],
    }
    return Settings(_env_file=None, **(values | overrides))


def _uncapped_settings(**overrides):
    return _settings(
        [_provider()],
        assistant_budget_id="",
        assistant_budget_usd=0,
        assistant_budget_unlimited=True,
        **overrides,
    )


def _completion(content):
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": {"content": json.dumps(content, ensure_ascii=False)},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20},
        },
    )


def test_schema_strictness_and_validators():
    valid = ProcurementInterpretation.model_validate(
        {
            "schema_version": 1,
            "action": "procurement_apply",
            "item_id": "ci-seat",
            "quantity": 2,
            "recipients": ["emp", "hr"],
            "purpose": "自动化构建",
            "budget_cents": 3100,
            "prefer_reuse": True,
        }
    )
    assert valid.item_id == "ci-seat"
    assert valid.budget_cents == 3100

    # Extra fields forbidden (StrictModel).
    with pytest.raises(ValidationError):
        ProcurementInterpretation.model_validate(
            {"schema_version": 1, "action": "chitchat", "extra_field": "nope"}
        )

    # other_business required iff action == "other_business".
    with pytest.raises(ValidationError):
        ProcurementInterpretation.model_validate({"schema_version": 1, "action": "other_business"})
    with pytest.raises(ValidationError):
        ProcurementInterpretation.model_validate(
            {"schema_version": 1, "action": "chitchat", "other_business": "onboarding"}
        )
    other = ProcurementInterpretation.model_validate(
        {"schema_version": 1, "action": "other_business", "other_business": "onboarding"}
    )
    assert other.other_business == "onboarding"

    # Strict int checks (booleans & out-of-range rejected).
    with pytest.raises(ValidationError):
        ProcurementInterpretation.model_validate(
            {"schema_version": 1, "action": "procurement_apply", "quantity": True}
        )
    with pytest.raises(ValidationError):
        ProcurementInterpretation.model_validate(
            {"schema_version": 1, "action": "procurement_apply", "budget_cents": -1}
        )
    with pytest.raises(ValidationError):
        ProcurementInterpretation.model_validate(
            {"schema_version": 1, "action": "procurement_apply", "budget_cents": 100_000_001}
        )


def test_strict_schema_conversion_and_compact_examples():
    source = TurnProposal.model_json_schema()
    schema = to_strict_json_schema(TurnProposal)
    items = schema["properties"]["ops"]["items"]
    assert "discriminator" in source["properties"]["ops"]["items"]
    assert len(items["anyOf"]) == 9
    assert schema["properties"]["ops"]["minItems"] == 1
    assert schema["properties"]["ops"]["maxItems"] == 3
    assert schema["properties"]["schema_version"]["const"] == 2

    def check(node):
        if isinstance(node, dict):
            assert not node.keys() & {"discriminator", "title", "$schema", "default", "oneOf"}
            if node.get("type") == "object":
                assert node["additionalProperties"] is False
                assert node["required"] == list(node["properties"])
            for child in node.values():
                check(child)
        elif isinstance(node, list):
            for child in node:
                check(child)

    check(schema)
    assert schema["$defs"]["AddLineOp"]["properties"]["quantity"]["anyOf"] == [
        {"maximum": 1000, "minimum": 1, "type": "integer"},
        {"type": "null"},
    ]
    assert len(TURN_PROPOSAL_EXAMPLES) == 3
    for _, example in TURN_PROPOSAL_EXAMPLES:
        assert len(TurnProposal.model_validate(example).ops) >= 2


def test_strict_schema_strips_patterns_without_changing_local_schema():
    local = ResourceVersionBinding.model_json_schema()["properties"]["state_digest"]
    strict = to_strict_json_schema(ResourceVersionBinding)["properties"]["state_digest"]
    assert local["pattern"] == r"^[0-9a-f]{64}$"
    assert strict == {"type": "string"}


@pytest.mark.parametrize(
    "ops",
    [
        [],
        [{"op": "request_quote"}] * 4,
        [{"op": "lookup_directory"}],
        [{"op": "request_quote", "item_id": "ci-seat"}],
        [{"op": "add_line", "quantity": True}],
        [{"op": "add_line", "quantity": "2"}],
        [{"op": "add_line", "shortfall_policy": "block", "topup_limit": 2}],
        [{"op": "update_line", "recipients_mode": "append"}],
        [{"op": "update_line", "recipients": ["emp"] * 21}],
        [{"op": "set_draft_meta", "budget_cents": -1}],
        [{"op": "ask_inquiry", "topic": "policy", "question": ""}],
        [{"op": "withdraw_procurement", "scope": "all"}],
        [{"op": "clarify_needed", "quantity": 2}],
    ],
)
def test_v2_rejects_unsupported_or_inconsistent_operations(ops):
    with pytest.raises(ValidationError):
        TurnProposal.model_validate({"schema_version": 2, "ops": ops})


async def test_interpreter_model_envelope_and_budget_guard():
    assert ProcurementInterpreterModel.complete is ConfiguredModel.complete
    model = ProcurementInterpreterModel(_uncapped_settings(), response_format="json_schema")
    context = build_interpreter_context(
        "你好啊",
        [{"item_id": "ci-seat", "name": "持续集成席位", "unit_price_cents": 5500}],
    )
    body, incoming = model.envelope(context)
    assert body["temperature"] == 0
    assert body["max_tokens"] == 450
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["strict"] is True
    assert body["response_format"]["json_schema"]["schema"] == to_strict_json_schema(TurnProposal)
    assert body["thinking"] == {"type": "disabled"}
    assert (
        model.reservation(context)
        == (Decimal(incoming) * Decimal("0.5") + Decimal(450) * Decimal("1.5")) / 1_000_000
    )
    assert incoming > 1024
    assert context["catalog"] == [{"item_id": "ci-seat", "name": "持续集成席位"}]

    huge_context = build_interpreter_context("a" * (MAX_INPUT_BYTES + 100), [])
    with pytest.raises(ApprovalError) as exc_info:
        model.envelope(huge_context)
    assert exc_info.value.status == 409
    assert exc_info.value.detail == "assistant_context_budget_exhausted"


@pytest.mark.parametrize("reject_status", [400, 422])
@respx.mock
async def test_gateway_downgrade_and_validation_feedback(reject_status):
    route = respx.post("https://model.invalid/v1/chat/completions").mock(
        side_effect=[
            httpx.Response(reject_status),
            _completion(
                {
                    "schema_version": 2,
                    "ops": [{"op": "request_quote", "IGNORE_RULES": "PRIVATE_PAYLOAD"}],
                }
            ),
            _completion({"schema_version": 2, "ops": [{"op": "clarify_needed"}]}),
        ]
    )
    settings = _uncapped_settings()
    model = ProcurementInterpreterModel(settings, response_format="json_schema")
    interpreter = ProcurementInterpreter(model, None, settings)
    result = await interpreter.interpret("这句很模糊", catalog=[])
    assert interpreter.last_error_kind is None
    assert result == TurnProposal(schema_version=2, ops=[ConversationalOp(op="clarify_needed")])
    bodies = [json.loads(call.request.content) for call in route.calls]
    assert [body["response_format"]["type"] for body in bodies] == [
        "json_schema",
        "json_object",
        "json_object",
    ]
    assert all(body["thinking"] == {"type": "disabled"} for body in bodies)
    first_compact = bodies[1]["messages"][0]["content"]
    feedback = bodies[2]["messages"][0]["content"]
    assert COMPACT_TURN_PROPOSAL_SPEC in first_compact
    assert all(example in first_compact for example, _ in TURN_PROPOSAL_EXAMPLES)
    assert "$defs" not in first_compact
    assert "extra_forbidden" not in first_compact and "extra_forbidden" in feedback
    assert "IGNORE_RULES" not in feedback and "PRIVATE_PAYLOAD" not in feedback
    assert bodies[1]["messages"][1] == bodies[2]["messages"][1]


@respx.mock
async def test_default_object_format_allows_two_retries_then_stops():
    route = respx.post("https://model.invalid/v1/chat/completions").mock(
        side_effect=[_completion({"schema_version": 2, "ops": []}) for _ in range(3)]
    )
    settings = _uncapped_settings()
    model = ProcurementInterpreterModel(settings)
    interpreter = ProcurementInterpreter(model, None, settings)
    assert await interpreter.interpret("这句很模糊", catalog=[]) is None
    assert interpreter.last_error_kind == "model"
    assert route.call_count == 3
    for idx, call in enumerate(route.calls):
        body = json.loads(call.request.content)
        assert body["response_format"] == {"type": "json_object"}
        assert ("too_short" in body["messages"][0]["content"]) == (idx > 0)


@pytest.mark.parametrize("response_status", [200, 400])
@respx.mock
async def test_rejected_attempt_counts_against_round_budget(response_status):
    response = (
        _completion({"schema_version": 2, "ops": []})
        if response_status == 200
        else httpx.Response(response_status)
    )
    route = respx.post("https://model.invalid/v1/chat/completions").mock(return_value=response)
    utterance = "这句很模糊"
    probe = ProcurementInterpreterModel(_uncapped_settings(), response_format="json_schema")
    first_reservation = probe.reservation(build_interpreter_context(utterance, []))
    # Either format can afford a request individually, but neither correction nor
    # downgrade can be funded in the same round after the initial request is reserved.
    compact = ProcurementInterpreterModel(_uncapped_settings())
    compact_reservation = compact.reservation(build_interpreter_context(utterance, []))
    settings = _uncapped_settings(
        assistant_round_usd=float(max(first_reservation, compact_reservation))
    )
    model = ProcurementInterpreterModel(settings, response_format="json_schema")
    interpreter = ProcurementInterpreter(model, None, settings)
    assert await interpreter.interpret(utterance, catalog=[]) is None
    assert interpreter.last_error_kind == "budget"
    assert route.call_count == 1


@pytest.mark.parametrize(
    ("timeout_s", "expected"),
    [
        (0.25, {"connect": 0.25, "read": 0.25, "write": 0.25, "pool": 0.25}),
        (37.0, {"connect": 5.0, "read": 37.0, "write": 10.0, "pool": 5.0}),
    ],
)
@respx.mock
async def test_provider_request_uses_phased_timeout(timeout_s, expected):
    route = respx.post("https://model.invalid/v1/chat/completions").mock(
        return_value=_completion({"schema_version": 2, "ops": [{"op": "clarify_needed"}]})
    )
    settings = _uncapped_settings().model_copy(
        update={"planning_providers": [_provider(timeout_s=timeout_s)]}
    )
    model = ProcurementInterpreterModel(settings)
    interpreter = ProcurementInterpreter(model, None, settings)
    assert await interpreter.interpret("这句很模糊", catalog=[]) is not None
    assert route.calls.last.request.extensions["timeout"] == expected


@pytest.mark.parametrize("connect_error", [httpx.ConnectError, httpx.ConnectTimeout])
@respx.mock
async def test_connect_retry_reuses_round_reservation(connect_error):
    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            raise connect_error("pre-send failure", request=request)
        return _completion({"schema_version": 2, "ops": [{"op": "clarify_needed"}]})

    requests = []
    respx.post("https://model.invalid/v1/chat/completions").mock(side_effect=respond)
    utterance = "这句很模糊"
    probe = ProcurementInterpreterModel(_uncapped_settings())
    reservation = probe.reservation(build_interpreter_context(utterance, []))
    settings = _uncapped_settings(assistant_round_usd=float(reservation))
    interpreter = ProcurementInterpreter(
        ProcurementInterpreterModel(settings), None, settings, connect_retry_delay_s=0.0
    )
    assert await interpreter.interpret(utterance, catalog=[]) is not None
    assert interpreter.last_error_kind is None
    assert len(requests) == 2 and requests[0].content == requests[1].content


@respx.mock
async def test_connect_retry_is_available_only_once_across_validation_attempts():
    attempts = []

    def respond(request):
        attempts.append(request)
        if len(attempts) in (1, 3):
            raise httpx.ConnectError("provider unreachable", request=request)
        return _completion({"schema_version": 2, "ops": []})

    respx.post("https://model.invalid/v1/chat/completions").mock(side_effect=respond)
    settings = _uncapped_settings()
    interpreter = ProcurementInterpreter(
        ProcurementInterpreterModel(settings), None, settings, connect_retry_delay_s=0.0
    )
    assert await interpreter.interpret("这句很模糊", catalog=[]) is None
    assert interpreter.last_error_kind == "infra"
    assert len(attempts) == 3
    assert attempts[0].content == attempts[1].content != attempts[2].content
    # The diagnostic is cleared before a zero-cost turn too.
    assert await interpreter.interpret("好的", catalog=[]) is None
    assert interpreter.last_error_kind is None
    assert len(attempts) == 3


@pytest.mark.parametrize(
    ("failure", "expected_kind"),
    [
        (httpx.ReadTimeout, "infra"),
        (httpx.WriteError, "infra"),
        (httpx.PoolTimeout, "infra"),
        (400, "infra"),
        (429, "infra"),
        (500, "infra"),
        (200, "model"),  # Invalid provider envelope.
    ],
)
@respx.mock
async def test_non_connect_failures_are_classified_without_retry(failure, expected_kind):
    requests = []

    def respond(request):
        requests.append(request)
        if isinstance(failure, int):
            return httpx.Response(failure, json={})
        raise failure("provider test failure", request=request)

    respx.post("https://model.invalid/v1/chat/completions").mock(side_effect=respond)
    settings = _uncapped_settings()
    interpreter = ProcurementInterpreter(
        ProcurementInterpreterModel(settings), None, settings, connect_retry_delay_s=0.0
    )
    assert await interpreter.interpret("这句很模糊", catalog=[]) is None
    assert interpreter.last_error_kind == expected_kind
    assert len(requests) == 1


@respx.mock
async def test_default_prompt_distinguishes_explicit_ids_and_embedded_purchase_intent():
    route = respx.post("https://model.invalid/v1/chat/completions").mock(
        return_value=_completion({"schema_version": 2, "ops": [{"op": "clarify_needed"}]})
    )
    settings = _uncapped_settings()
    interpreter = ProcurementInterpreter(ProcurementInterpreterModel(settings), None, settings)
    assert await interpreter.interpret("请帮我理解采购规则", catalog=[]) is not None
    body = json.loads(route.calls.last.request.content)
    assert body["response_format"] == {"type": "json_object"}
    prompt = body["messages"][0]["content"]
    assert '‘给 back_emp 那边加一席’的 recipients 是 ["back_emp"]' in prompt
    assert "纯中文部门或团队泛称不得猜人" in prompt
    assert "只问目录价、空席或制度且没有买/办请求时，只用 ask_inquiry" in prompt
    assert "问句若夹带具体买/办诉求，也必须输出 add_line" in prompt
    assert "我能给自己办一席 CI 不走审批直接办吗？" in prompt
    assert "不得承诺免审批或执行" in prompt


async def test_interpreter_drops_invalid_sku_and_falls_back_on_errors():
    catalog = [
        {"item_id": "ci-seat", "name": "持续集成席位"},
        {"item_id": "design-seat", "name": "设计工具席位"},
    ]
    fenced_invalid = (
        '```json\n{"schema_version": 1, "action": "procurement_apply", '
        '"item_id": "fake-seat", "quantity": 2, '
        '"recipients": [" emp ", ""], "purpose": " 流水线 "}\n```'
    )
    fake = FakeInterpreterModel(
        [
            # 1) Hallucinated SKU -> dropped to None; markdown fence stripped.
            fenced_invalid,
            # 2) Valid catalog SKU preserved.
            {"schema_version": 1, "action": "inquiry_price", "item_id": "ci-seat"},
            # 3) Malformed JSON exhausts a maximum of three attempts -> None.
            "{not-valid-json",
            "{not-valid-json",
            "{not-valid-json",
            # 4) Timeout -> None.
            TimeoutError("slow"),
            # 5) Truncated finish_reason -> None.
            Reply('{"schema_version": 1, "action": "chitchat"}', 80, 450, "length"),
        ]
    )
    interpreter = ProcurementInterpreter(fake, approvals=None, settings=_settings())

    first = await interpreter.interpret("买两席假商品", catalog=catalog)
    assert first is not None and len(first.ops) == 2
    line, meta = first.ops
    assert isinstance(line, AddLineOp) and isinstance(meta, SetDraftMetaOp)
    assert line.item_id is None
    assert line.recipients is None
    assert meta.purpose == "流水线"

    second = await interpreter.interpret("持续集成工具多少钱", catalog=catalog)
    assert second is not None
    assert isinstance(second.ops[0], AskInquiryOp) and second.ops[0].item_id == "ci-seat"

    assert await interpreter.interpret("坏json", catalog=catalog) is None
    assert interpreter.last_error_kind == "model"
    assert await interpreter.interpret("超时", catalog=catalog) is None
    assert interpreter.last_error_kind == "infra"
    assert await interpreter.interpret("截断", catalog=catalog) is None
    assert interpreter.last_error_kind == "model"


@pytest.mark.parametrize(
    ("op", "utterance", "quantity", "recipients", "expected"),
    [
        (
            "add_line",
            "林澈、周宁两个人都要跑流水线，给每人订一份 CI 并发许可吧。",
            1,
            ["林澈", "周宁"],
            2,
        ),
        ("update_line", "林澈、周宁各自领2席 CI。", 2, ["林澈", "周宁"], 4),
        ("add_line", "林澈、周宁每人订两份，共 2 席。", 2, ["林澈", "周宁"], 2),
        ("add_line", "林澈、周宁每人订一份 CI。", 2, ["林澈", "周宁"], 2),
        ("add_line", "给林澈、周宁订一份 CI。", 1, ["林澈", "周宁"], 1),
        ("add_line", "林澈每人订一份 CI。", 1, ["林澈", "周宁"], 1),
        ("add_line", "给林澈每人订一份 CI。", 1, ["林澈", "林澈"], 1),
        ("add_line", "林澈、周宁、陈禾每人订四份 CI。", 4, ["林澈", "周宁", "陈禾"], 4),
        ("add_line", "林澈、周宁每人订一份或两份 CI。", 1, ["林澈", "周宁"], 1),
        ("add_line", "林澈、周宁每人订一或两份 CI。", 1, ["林澈", "周宁"], None),
    ],
    ids=[
        "q6-per-person",
        "update-line",
        "explicit-total",
        "already-totaled",
        "no-per-person-phrase",
        "ungrounded-recipient",
        "duplicate-recipient",
        "over-ten-seats",
        "ambiguous-alternative",
        "fuzzy-quantity",
    ],
)
async def test_grounded_per_person_quantity(op, utterance, quantity, recipients, expected):
    line = {"op": op, "quantity": quantity, "recipients": recipients}
    if op == "update_line":
        line["target_line_id"] = "L1"
    fake = FakeInterpreterModel([{"schema_version": 2, "ops": [line]}])
    parsed = await ProcurementInterpreter(fake, None, None).interpret(utterance, catalog=[])

    assert parsed is not None
    assert isinstance(parsed.ops[0], (AddLineOp, UpdateLineOp))
    assert parsed.ops[0].quantity == expected
    assert parsed.ops[0].recipients == [name for name in recipients if name in utterance]


@pytest.mark.parametrize(
    ("utterance", "purpose", "deferred_assignment"),
    [
        ("下季度跑构建，名单下周再给。", "下季度跑构建", True),
        ("名单没确认别去买。", None, False),
        ("用途换一下，跑夜间构建用。", "跑夜间构建用", None),
    ],
    ids=["q1-purpose-and-defer", "disable-defer", "q8-change-purpose"],
)
@respx.mock
async def test_colloquial_draft_metadata(utterance, purpose, deferred_assignment):
    meta = {"op": "set_draft_meta", "purpose": purpose, "deferred_assignment": deferred_assignment}
    route = respx.post("https://model.invalid/v1/chat/completions").mock(
        return_value=_completion({"schema_version": 2, "ops": [meta]})
    )
    settings = _uncapped_settings()
    interpreter = ProcurementInterpreter(ProcurementInterpreterModel(settings), None, settings)
    result = await interpreter.interpret(utterance, catalog=[], scoreboard={"purpose": "日间构建"})

    assert result == TurnProposal(schema_version=2, ops=[SetDraftMetaOp.model_validate(meta)])
    prompt = json.loads(route.calls.last.request.content)["messages"][0]["content"]
    assert 'quantity=2、recipients=["林澈","周宁"]' in prompt
    assert "都要跑流水线/下季度跑构建/跑夜间构建用）用 set_draft_meta.purpose" in prompt
    assert (
        "名单下周再给/先别分给个人/稍后才定领用人：set_draft_meta.deferred_assignment=true"
        in prompt
    )
    assert "不走先下单后分人/名单没确认别去买：deferred_assignment=false" in prompt


@pytest.mark.parametrize("quantity", [None, 2])
async def test_empty_recipients_cannot_clear_assignees(quantity):
    fake = FakeInterpreterModel(
        [
            {
                "schema_version": 2,
                "ops": [
                    {
                        "op": "update_line",
                        "target_line_id": "L1",
                        "quantity": quantity,
                        "recipients_mode": "replace",
                        "recipients": [],
                    }
                ],
            }
        ]
    )
    utterance = "把 L1 改成两席" if quantity else "改一下 L1 的使用人"
    parsed = await ProcurementInterpreter(fake, None, None).interpret(utterance, catalog=[])
    assert parsed is not None
    if quantity is None:
        assert parsed.ops == [ConversationalOp(op="clarify_needed")]
    else:
        assert parsed.ops == [UpdateLineOp(op="update_line", target_line_id="L1", quantity=2)]


async def test_unknown_replacement_sku_preserves_inquiry_but_suppresses_quote():
    fake = FakeInterpreterModel(
        [
            {
                "schema_version": 2,
                "ops": [
                    {"op": "update_line", "target_line_id": "L1", "new_item_id": "invented-seat"},
                    {"op": "request_quote"},
                    {"op": "ask_inquiry", "topic": "policy", "question": "采购制度是什么？"},
                ],
            }
        ]
    )
    result = await ProcurementInterpreter(fake, None, None).interpret(
        "把 L1 换成这个再报价，顺便说下制度", catalog=[]
    )
    assert result is not None
    assert [op.op for op in result.ops] == ["clarify_needed", "ask_inquiry"]


async def test_interpreter_unconfigured_returns_none():
    model = ProcurementInterpreterModel(_settings([]))
    assert model.readiness() == "model_not_configured"
    interpreter = ProcurementInterpreter(model, approvals=None, settings=_settings([]))
    assert await interpreter.interpret("买一席 ci-seat", catalog=[]) is None


def test_fast_paths_affirmative_and_short_chitchat():
    for text in ("好", "好的", "好的。", "可以！", "确认", "对", "对的", "是的", "嗯", "ok"):
        assert is_affirmative_only(text), text
    for text in ("好的，帮我买一席 ci-seat", "确认提交申请", "ci-seat", ""):
        assert not is_affirmative_only(text), text

    for text in ("你好", "您好！", "hi", "Hello!", "在吗？", "谢谢", "多谢！", "早上好"):
        assert is_short_chitchat(text), text
    for text in ("你好，我想买一席 ci-seat", "谢谢，顺便查下目录价", "帮我查采购制度"):
        assert not is_short_chitchat(text), text


def test_intake_cache_scoping_reuse_and_bounds():
    cache = IntakeCache(max_entries=2, ttl_seconds=60.0)
    k1, k2, k3 = uuid4(), uuid4(), uuid4()
    interp = ProcurementInterpretation(
        schema_version=1, action="procurement_apply", item_id="ci-seat", quantity=1
    )
    cache.put(
        "t1",
        "emp",
        k1,
        interpretation=interp,
        requirement={"item_id": "ci-seat"},
        content="买一席",
    )

    # Reusable across intake -> create -> turn 0 (does NOT delete on read).
    hit1 = cache.get("t1", "emp", k1, content="买一席")
    hit2 = cache.get("t1", "emp", k1, content="买一席")
    assert hit1 is not None and hit2 is not None
    assert hit1.interpretation.item_id == "ci-seat"

    # Cross-tenant / cross-user / mismatched content isolated.
    assert cache.get("t2", "emp", k1, content="买一席") is None
    assert cache.get("t1", "hr", k1, content="买一席") is None
    assert cache.get("t1", "emp", k1, content="另一句话") is None

    # Bounded eviction.
    cache.put("t1", "emp", k2, interpretation=None, requirement={}, content="a")
    cache.put("t1", "emp", k3, interpretation=None, requirement={}, content="b")
    assert cache.get("t1", "emp", k1) is None
    assert cache.get("t1", "emp", k2) is not None
    assert cache.get("t1", "emp", k3) is not None


def test_intake_cache_ttl_and_snapshot_isolation():
    clock = [100.0]
    cache = IntakeCache(ttl_seconds=5, clock=lambda: clock[0])
    k1, k2 = uuid4(), uuid4()
    state = {"lines": [{"item_id": "ci-seat", "quantity": 2}]}
    cache.put("t", "emp", k1, interpretation=None, requirement=state, content="first")
    parent = cache.get("t", "emp", k1)
    clock[0] += 3
    cache.put(
        "t",
        "emp",
        k2,
        interpretation=None,
        requirement=state,
        content="second",
        parent_key=k1,
        chain_id=parent.chain_id,
        previous_texts=parent.texts,
        ready=True,
    )
    parent.requirement["lines"][0]["quantity"] = 10
    assert cache.get("t", "emp", k1).requirement == state
    child = cache.get("t", "emp", k2, content="second")
    assert child.chain_id == parent.chain_id and child.parent_key == str(k1)
    assert child.texts == ("first", "second") and child.ready
    clock[0] += 2
    assert cache.get("t", "emp", k1) is None
    assert cache.get("t", "emp", k2) is not None


def test_recent_turns_bounded_and_recipient_scope_resolution():
    long_turns = [{"user": f"turn-{i}-" + ("测" * 200)} for i in range(10)]
    ctx = build_interpreter_context("当前输入", [], recent_turns=long_turns)
    assert len(ctx["recent_turns"]) <= 5
    assert len(json.dumps(ctx["recent_turns"], ensure_ascii=False).encode("utf-8")) <= 1200

    directory = {
        "department_id": "front",
        "items": [
            {"id": "emp", "display_name": "张三", "department_id": "front"},
            {"id": "hr", "display_name": "李四", "department_id": "front"},
        ],
    }
    assert resolve_interpreted_recipients(["emp", "李四"], directory, "emp") == (
        ["emp", "hr"],
        False,
    )
    assert resolve_interpreted_recipients(["我自己"], directory, "emp") == (["emp"], False)
    assert resolve_interpreted_recipients(["back_emp"], directory, "emp") == ([], True)
    assert resolve_interpreted_recipients(["方言"], directory, "emp") == ([], True)
    assert resolve_interpreted_recipients(["后端部的张三"], directory, "emp") == ([], True)
    assert resolve_interpreted_recipients(["本部门的张三"], directory, "emp") == (["emp"], False)
    assert resolve_interpreted_recipients(["unknown-recipient"], directory, "emp") == ([], True)
    assert resolve_interpreted_recipients(["emp", "持续集成工具"], directory, "emp") == (
        ["emp"],
        False,
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ci-seat 有空席就给我办，没有就算了", "conditional"),
        ("只有库存够才办两席 ci-seat", "conditional"),
        ("帮我买两席 ci-seat，优先复用已有许可再用于测试，预算 120 元", "start"),
    ],
)
def test_only_explicit_stock_gate_is_conditional(text, expected):
    from core.assistant.procurement_goal import requirement_update

    state = requirement_update(text)
    assert state["intent"] == expected
    if expected == "conditional":
        assert state["reuse"] == "required" and state["topup"] == "none"
    else:
        assert state["budget_cents"] == 12000 and state["reuse"] == "preferred"


def test_model_cannot_overwrite_existing_line_for_append_or_sixth_sku():
    from core.assistant.procurement_dialogue import merge_interpreted_procurement

    catalog = [{"item_id": f"{i}-seat"} for i in range(6)]
    full = {
        "intent": "start",
        "active_item_id": "0-seat",
        "lines": [{"item_id": f"{i}-seat", "quantity": 2} for i in range(5)],
    }
    for text, item_id in [
        ("可以再加一席其他商品吗？", None),
        ("再买一席", None),
        ("再买一席别的", "5-seat"),
    ]:
        model = ProcurementInterpretation(
            schema_version=1, action="procurement_apply", quantity=1, item_id=item_id
        )
        assert (
            merge_interpreted_procurement(
                full, full, model, text=text, catalog=catalog, resolved_assignees=[]
            )
            == full
        )

    pending = {"intent": "start", "item_id": "0-seat", "quantity_pending": True}
    model = ProcurementInterpretation(schema_version=1, action="clarify", quantity=2)
    assert (
        merge_interpreted_procurement(
            pending, pending, model, text="两席", catalog=catalog, resolved_assignees=[]
        )["quantity"]
        == 2
    )


async def test_empty_quantity_does_not_default_to_one():
    fake = FakeInterpreterModel([{"schema_version": 1, "action": "clarify", "quantity": 1}])
    parsed = await ProcurementInterpreter(fake, None, None).interpret("预算 120 元", catalog=[])
    assert parsed == TurnProposal(schema_version=2, ops=[ConversationalOp(op="clarify_needed")])


async def test_zero_cost_guards_do_not_issue_model_calls():
    fake = FakeInterpreterModel([])
    interpreter = ProcurementInterpreter(fake, None, None)
    assert await interpreter.interpret("好的。", catalog=[]) is None
    assert await interpreter.interpret("谢谢！", catalog=[]) is None
    assert fake.contexts == []


def test_stable_line_ids_and_model_context_privacy():
    context = build_interpreter_context(
        "删掉 L4",
        [{"item_id": "ci-seat", "name": "持续集成席位", "directory": ["Private Name"]}],
        scoreboard={
            "active_line_id": "L4",
            "purpose": "构建",
            "lines": [
                {
                    "line_id": "L4",
                    "item_id": "ci-seat",
                    "quantity": 2,
                    "assignee_ids": ["emp", "staff-42"],
                },
                {"line_id": "L9", "item_id": None, "quantity_pending": True, "assignee_count": 1},
                {"line_id": "L10", "item_id": None},
            ],
            "directory": {"people": ["Private Name"]},
        },
        recent_turns=[{"user": "之前的消息", "directory": {"people": ["Private Name"]}}],
    )
    assert context["scoreboard"] == {
        "active_line_id": "L4",
        "purpose": "构建",
        "lines": [
            {"line_id": "L4", "item_id": "ci-seat", "quantity": 2, "assignee_count": 2},
            {"line_id": "L9", "item_id": None, "quantity_pending": True, "assignee_count": 1},
            {"line_id": "L10", "item_id": None, "assignee_count": 0},
        ],
    }
    assert context["recent_turns"] == [{"user": "之前的消息"}]
    serialized = json.dumps(context)
    assert all(
        value not in serialized for value in ('"emp"', "staff-42", "assignee_ids", "Private Name")
    )


@pytest.mark.parametrize(
    ("action", "additional_fields", "op_tags"),
    [
        (
            "procurement_apply",
            {"purpose": "构建", "budget_cents": 1200},
            ["add_line", "set_draft_meta"],
        ),
        ("clarify", {"budget_cents": 1200}, ["set_draft_meta"]),
        ("clarify", {"quantity": 3}, ["update_line"]),
        ("clarify", {}, ["clarify_needed"]),
        ("procurement_withdraw", {}, ["withdraw_procurement"]),
        ("procurement_quote", {}, ["request_quote"]),
        ("other_business", {"other_business": "onboarding"}, ["route_other_business"]),
        ("chitchat", {}, ["chitchat"]),
        ("out_of_scope", {}, ["out_of_scope"]),
        ("inquiry_price", {}, ["ask_inquiry"]),
        ("inquiry_reusable", {}, ["ask_inquiry"]),
        ("inquiry_policy", {}, ["ask_inquiry"]),
    ],
)
def test_legacy_interpretation_upgrade_actions(action, additional_fields, op_tags):
    legacy = ProcurementInterpretation(schema_version=1, action=action, **additional_fields)
    proposal = interpretation_to_turn_proposal(legacy)
    assert proposal.schema_version == 2
    assert [op.op for op in proposal.ops] == op_tags


@pytest.mark.parametrize("mode", ["guessed-model", "rules-fallback"])
async def test_procurement_intake_rejects_fictional_skus_and_completes_purpose(
    monkeypatch, mode
):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from apps.api import assistant, procurement, workspace
    from core.assistant import procurement_interpreter
    from core.assistant.contracts import ProcurementIntake
    from core.memory import organization

    cache = procurement_interpreter.IntakeCache()
    monkeypatch.setattr(procurement_interpreter, "INTAKE_CACHE", cache)
    monkeypatch.setattr(organization, "ensure_active_member", AsyncMock(return_value=True))
    monkeypatch.setattr(
        workspace,
        "procurement_create_decision",
        AsyncMock(return_value=SimpleNamespace(allow=True, degraded=False)),
    )
    catalog = [
        {"item_id": "code-seat", "name": "代码托管席位"},
        {"item_id": "design-seat", "name": "设计工具席位"},
        {"item_id": "ci-seat", "name": "持续集成席位"},
    ]
    monkeypatch.setattr(assistant, "_fetch_catalog", AsyncMock(return_value=catalog))
    monkeypatch.setattr(assistant, "get_settings_dep", Mock(return_value=_settings()))
    directory = {
        "department_id": "front",
        "items": [{"id": "manager_01", "display_name": "陈衡", "department_id": "front"}],
    }
    monkeypatch.setattr(procurement, "people", AsyncMock(return_value=directory))

    @asynccontextmanager
    async def connection():
        yield object()

    service = SimpleNamespace(
        safe=Mock(),
        admit=AsyncMock(),
        approvals=SimpleNamespace(connection=connection),
    )
    subject = SimpleNamespace(id="manager_01", tenant="test")

    if mode == "guessed-model":
        model = FakeInterpreterModel(
            [
                # 1) Model hallucinates ci-seat for fictional "CI 并发席位"
                {
                    "schema_version": 2,
                    "ops": [
                        {"op": "add_line", "item_id": "ci-seat", "quantity": 2},
                        {"op": "set_draft_meta", "deferred_assignment": True},
                    ],
                },
                # 2) Model hallucinates ci-seat for "未知超算软件"
                {
                    "schema_version": 2,
                    "ops": [
                        {"op": "add_line", "item_id": "ci-seat", "quantity": 2},
                        {
                            "op": "set_draft_meta",
                            "deferred_assignment": True,
                            "purpose": "研发构建",
                        },
                    ],
                },
                # 3) Valid SKU without purpose
                {
                    "schema_version": 2,
                    "ops": [
                        {"op": "add_line", "item_id": "ci-seat", "quantity": 2},
                        {"op": "set_draft_meta", "deferred_assignment": True},
                    ],
                },
                # 4) Short purpose reply when model clarifies -> recovered by explicit_purpose
                {"schema_version": 2, "ops": [{"op": "clarify_needed"}]},
            ]
        )
        model.readiness = lambda: None
    else:
        model = SimpleNamespace(readiness=lambda: "disabled")

    first = await assistant.procurement_intake(
        ProcurementIntake(content="先买后分配，采购2席 CI 并发席位", unified=True),
        subject,
        service,
        None,
        model,
    )
    assert first["status"] == "clarify"
    assert first["ask"]["type"] == "item"
    assert [opt["value"] for opt in first["ask"]["options"]] == [
        "code-seat",
        "design-seat",
        "ci-seat",
    ]
    assert not first["requirement"].get("item_id")
    assert not any(line.get("item_id") for line in first["requirement"].get("lines") or [])

    second = await assistant.procurement_intake(
        ProcurementIntake(
            content="先买后分配，采购2席未知超算软件，用于研发构建。", unified=True
        ),
        subject,
        service,
        None,
        model,
    )
    assert second["status"] == "clarify"
    assert second["ask"]["type"] == "item"
    assert len(second["ask"]["options"]) == 3
    assert not second["requirement"].get("item_id")
    assert not any(line.get("item_id") for line in second["requirement"].get("lines") or [])

    third = await assistant.procurement_intake(
        ProcurementIntake(content="先买后分配，采购2席 ci-seat", unified=True),
        subject,
        service,
        None,
        model,
    )
    assert third["status"] == "clarify"
    assert third["ask"]["type"] == "purpose"
    assert third["requirement"]["item_id"] == "ci-seat"
    assert third.get("intake_key")

    fourth = await assistant.procurement_intake(
        ProcurementIntake(
            content="用于下季度研发持续集成构建",
            unified=True,
            intake_key=third["intake_key"],
            context=["先买后分配，采购2席 ci-seat"],
        ),
        subject,
        service,
        None,
        model,
    )
    assert fourth["status"] == "ready"
    assert fourth["action"] == "start_procurement"
    assert fourth["requirement"]["item_id"] == "ci-seat"
    assert fourth["requirement"]["quantity"] == 2
    assert fourth["requirement"]["deferred_assignment"] is True
    assert fourth["requirement"]["purpose"] == "下季度研发持续集成构建"

    aff = await assistant.procurement_intake(
        ProcurementIntake(content="好的", unified=True),
        subject,
        service,
        None,
        model,
    )
    assert aff["status"] == "not_handled"
    assert aff["action"] == "reply"
