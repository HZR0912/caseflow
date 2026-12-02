"""Unit tests for the procurement natural-language interpreter (zero external API calls)."""

from __future__ import annotations

import json
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from apps.api.settings import PlanningProvider, Settings
from core.assistant.model import ConfiguredModel, Reply
from core.assistant.procurement_dialogue import resolve_interpreted_recipients
from core.assistant.procurement_interpreter import (
    MAX_INPUT_BYTES,
    IntakeCache,
    ProcurementInterpretation,
    ProcurementInterpreter,
    ProcurementInterpreterModel,
    build_interpreter_context,
    is_affirmative_only,
    is_short_chitchat,
)
from core.errors import ApprovalError
from pydantic import SecretStr, ValidationError
from scripts import procurement_formal_budget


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


def _provider(name="deepseek", model="deepseek-flash"):
    return PlanningProvider(
        name=name,
        model=model,
        base_url="https://model.invalid/v1",
        api_key=SecretStr("synthetic-not-a-secret"),
        input_usd_per_million=0.5,
        output_usd_per_million=1.5,
    )


def _settings(providers=None):
    return Settings(
        assistant_model_enabled=True,
        assistant_budget_id="unit-test-budget",
        assistant_budget_usd=0.5,
        assistant_round_usd=0.05,
        planning_providers=providers if providers is not None else [],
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


async def test_interpreter_model_envelope_and_budget_guard(tmp_path, monkeypatch):
    # Must NOT override ConfiguredModel.complete so guard_product meters every call.
    assert ProcurementInterpreterModel.complete is ConfiguredModel.complete

    settings = _settings([_provider("deepseek", "deepseek-flash")])
    captured_bodies = []

    def handler(request):
        body = json.loads(request.content)
        captured_bodies.append(body)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps({"schema_version": 1, "action": "chitchat"})
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    model = ProcurementInterpreterModel(settings, client=client)
    context = build_interpreter_context(
        "你好啊",
        [{"item_id": "ci-seat", "name": "持续集成席位", "unit_price_cents": 5500}],
    )
    body, incoming = model.envelope(context)
    assert body["temperature"] == 0
    assert body["max_tokens"] == 450
    assert body["response_format"] == {"type": "json_object"}
    assert body["thinking"] == {"type": "disabled"}
    assert (
        model.reservation(context)
        == (Decimal(incoming) * Decimal("0.5") + Decimal(450) * Decimal("1.5")) / 1_000_000
    )
    assert incoming > 1024
    # Catalog contains only item_id + name (no price or staff directory).
    assert context["catalog"] == [{"item_id": "ci-seat", "name": "持续集成席位"}]

    # Enforce MAX_INPUT_BYTES.
    huge_context = build_interpreter_context("a" * (MAX_INPUT_BYTES + 100), [])
    with pytest.raises(ApprovalError) as exc_info:
        model.envelope(huge_context)
    assert exc_info.value.status == 409
    assert exc_info.value.detail == "assistant_context_budget_exhausted"

    # Verify guard_product monkeypatch on ConfiguredModel.complete meters interpreter calls.
    original_complete = ConfiguredModel.complete
    budget_file = tmp_path / "formal-v3-budget.json"
    procurement_formal_budget.journal(budget_file).update(claim=True)
    monkeypatch.setattr(ConfiguredModel, "complete", original_complete)
    try:
        procurement_formal_budget.guard_product(budget_file)
        reply = await model.complete(context)
        assert json.loads(reply.content)["action"] == "chitchat"
        assert len(captured_bodies) == 1
        ledger = json.loads(budget_file.read_text(encoding="utf-8"))
        assert ledger["calls"] == 1
    finally:
        ConfiguredModel.complete = original_complete
        await client.aclose()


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
            # 3) Malformed JSON -> None.
            "{not-valid-json",
            # 4) Timeout -> None.
            TimeoutError("slow"),
            # 5) HTTP error -> None.
            httpx.ConnectError("down"),
            # 6) Truncated finish_reason -> None.
            Reply('{"schema_version": 1, "action": "chitchat"}', 80, 450, "length"),
        ]
    )
    interpreter = ProcurementInterpreter(fake, approvals=None, settings=_settings())

    first = await interpreter.interpret("买两席假商品", catalog=catalog)
    assert first is not None
    assert first.action == "procurement_apply"
    assert first.item_id is None
    assert first.recipients is None
    assert first.purpose == "流水线"

    second = await interpreter.interpret("持续集成工具多少钱", catalog=catalog)
    assert second is not None and second.item_id == "ci-seat"

    assert await interpreter.interpret("坏json", catalog=catalog) is None
    assert await interpreter.interpret("超时", catalog=catalog) is None
    assert await interpreter.interpret("断网", catalog=catalog) is None
    assert await interpreter.interpret("截断", catalog=catalog) is None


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


def test_intake_cache_ttl_and_snapshot_isolation(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("core.assistant.procurement_interpreter.time.monotonic", lambda: clock[0])
    cache = IntakeCache(ttl_seconds=5)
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
    assert parsed.quantity is None
