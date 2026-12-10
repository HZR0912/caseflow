"""Real PostgreSQL/OPA with synthetic HTTP models: thinking preferences never authorize retries."""

import asyncio
import json
from contextlib import asynccontextmanager
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from apps.api.assistant import (
    aftercare_classifier_model,
    followup_model,
    interpreter_model,
    routing_model,
    run_model,
)
from apps.api.settings import PlanningProvider
from core.assistant.aftercare_classifier import AftercareClassifier
from core.assistant.followup_model import FollowupModel
from core.assistant.model import ConfiguredModel
from core.assistant.procurement_interpreter import INTAKE_CACHE, ProcurementInterpreterModel
from core.assistant.routing import RoutingModel
from core.assistant.service import Conversations
from core.graph.approval_service import digest
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from tests.test_assistant_thinking_mode import response
from tests.test_c3_choice_fix_integration import OFFBOARDING, ORIGINAL
from tests.test_d2_assistant_integration import BASE, new, ok, post
from tests.test_d8_followup_integration import path, read, submitted
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import decide, procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration
ROUTING = "/v1/assistant/routing"
INTAKE = "/v1/assistant/procurement-intake"


@asynccontextmanager
async def configured(c, dependency, adapter, handler, **overrides):
    settings = getattr(c["api"].state, "settings", c["holder"][0])
    settings.assistant_model_enabled = True
    settings.assistant_budget_id = "thinking-" + str(uuid4())
    settings.assistant_budget_usd = 0.10
    settings.assistant_round_usd = 0.04
    provider = PlanningProvider(
        name="transport-double",
        model="qwen-plus",
        base_url="https://model.invalid/v1",
        api_key=SecretStr("synthetic-not-a-secret"),
        input_usd_per_million=1,
        output_usd_per_million=1,
    )
    settings.planning_providers = [provider]
    for name, value in overrides.items():
        setattr(settings, name, value)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        model = adapter(settings, client)
        c["api"].dependency_overrides[dependency] = lambda: model
        yield model


async def sql(c, query, params=(), *, rows=False):
    async with c["service"].connection() as conn:
        cursor = await conn.execute(query, params)
        return await cursor.fetchall() if rows else None


async def budget(c, model):
    return await sql(
        c,
        "SELECT reserved_usd FROM assistant_model_budgets WHERE budget_id=%s",
        (model.settings.assistant_budget_id,),
        rows=True,
    )


def no_http(_):
    pytest.fail("replay/rule/denial must not issue HTTP")


def assert_error(response, status, detail):
    assert response.status_code == status, response.text
    assert response.json()["detail"] == detail


async def test_legacy_turn_and_run_rows_replay_and_deep_turn_changes_hash(closed):
    c = closed
    sid = await new(c)
    subject = c["service"].current_subject("emp", c["tenant"])
    key = str(uuid4())
    body = dict(turn_key=key, expected_version=0, content="历史需求")
    run_body = dict(turn_key=key, expected_version=1)
    conv = Conversations(c["service"])
    # Seed old formats explicitly, independent of the new input models/handlers.
    async with c["service"].connection() as conn, conn.transaction():
        await conn.execute("UPDATE memory_sessions SET version=1 WHERE id=%s", (sid,))
        await conn.execute(
            "INSERT INTO assistant_turns(session_id,turn_key,input_hash,version,content) "
            "VALUES(%s,%s,%s,1,%s)",
            (
                sid,
                key,
                digest({**body, "facts": {}}),
                conv.seal(subject, sid, {"content": body["content"], "facts": {}}),
            ),
        )
        await conn.execute(
            "INSERT INTO assistant_runs(session_id,turn_key,source_version,input_hash,status,"
            "mode,lease_until,payload,model_calls,reserved_usd) "
            "VALUES(%s,%s,1,%s,'completed','model',now(),%s,1,0.001)",
            (sid, key, digest(run_body), conv.seal(subject, sid, {"message": "历史结果"})),
        )
    async with configured(c, run_model, ConfiguredModel, no_http) as model:
        for mode in [{}, {"thinking_mode": "fast"}, {"thinking_mode": None}]:
            saved = ok(await post(c, f"/{sid}/turns", {**body, **mode}))
            assert saved == dict(turn_key=key, version=1, replayed=True)
        assert_error(
            await post(c, f"/{sid}/turns", {**body, "thinking_mode": "deep"}),
            409,
            "assistant_turn_key_payload_mismatch",
        )
        first = ok(await post(c, f"/{sid}/runs", {**run_body, "thinking_mode": "deep"}))
        assert first["result"] == {"message": "历史结果"}
        assert ok(await post(c, f"/{sid}/runs", run_body)) == first
        assert_error(
            await post(c, f"/{sid}/runs", {**run_body, "expected_version": 2}),
            409,
            "assistant_run_key_payload_mismatch",
        )
        deep_turn = dict(
            turn_key=str(uuid4()), expected_version=1, content="新的需求", thinking_mode="deep"
        )
        assert ok(await post(c, f"/{sid}/turns", deep_turn))["version"] == 2
        assert ok(await post(c, f"/{sid}/turns", deep_turn))["replayed"]
        assert_error(
            await post(c, f"/{sid}/turns", {**deep_turn, "thinking_mode": "fast"}),
            409,
            "assistant_turn_key_payload_mismatch",
        )
        assert await budget(c, model) == []


async def test_deep_routing_claim_replay_and_choice_keep_text_hash(closed):
    c = closed
    calls = []
    entered, release = asyncio.Event(), asyncio.Event()
    unknown = "帮我安排刚才说的两项"
    key = str(uuid4())

    async def send(request):
        calls.append(json.loads(request.content))
        entered.set()
        await release.wait()
        return response(
            {
                "schema_version": 1,
                "kind": "business",
                "business": "offboarding",
                "second": "onboarding",
            },
            outgoing=901,
        )

    async def route(text, mode=None, routing_key=key):
        body = {"text": text}
        if mode is not None:
            body["thinking_mode"] = mode
        return await c["client"].post(
            ROUTING,
            headers={**auth("hr"), "Idempotency-Key": routing_key},
            json=body,
        )

    async with configured(c, routing_model, RoutingModel, send) as model:
        task = asyncio.create_task(route(unknown, "deep"))
        try:
            await asyncio.wait_for(entered.wait(), 10)
            pending = ok(await route(unknown, "fast"))
            assert pending["reason"] == "assistant_routing_in_progress_or_interrupted"
            before = await budget(c, model)
        finally:
            release.set()
        first = ok(await task)
        assert first["kind"] == "business", first
        assert ok(await route(unknown)) == first
        assert_error(
            await route(unknown + "。", "deep"), 409, "assistant_routing_key_payload_mismatch"
        )
        assert len(calls) == 1 and calls[0]["max_tokens"] == 2048
        assert await budget(c, model) == before

        # A rule-only deep routing writes the same text hash, including the clause lookup path.
        choice_key = str(uuid4())
        choice = ok(await route(ORIGINAL, "deep", choice_key))
        assert choice["can_scope_choice"] and choice["usage"]["model_calls"] == 0
        assert ok(await route(ORIGINAL, "fast", choice_key)) == choice
        sid = await new(c, who="hr")
        saved = ok(
            await post(
                c,
                f"/{sid}/turns",
                dict(
                    turn_key=str(uuid4()),
                    expected_version=0,
                    content=ORIGINAL,
                    routing_key=choice_key,
                ),
                "hr",
            )
        )
        assert not saved["business_clarification"]
        view = ok(await c["client"].get(f"{BASE}/{sid}", headers=auth("hr")))
        assert view["turns"][0]["selected_content"] == OFFBOARDING

        # Also seed a completed pre-feature routing record directly.
        old_key = str(uuid4())
        old = {**choice, "routing_key": old_key}
        await sql(
            c,
            "INSERT INTO assistant_routings(tenant,owner_id,routing_key,input_hash,"
            "status,result,mode,provider,model) VALUES(%s,'hr',%s,%s,'completed',%s,"
            "'rules','old','old')",
            (c["tenant"], old_key, digest(ORIGINAL), Jsonb(old)),
        )
        assert ok(await route(ORIGINAL, "deep", old_key)) == old
        assert len(calls) == 1 and await budget(c, model) == before


async def test_deep_run_first_mode_replay_usage_and_budget(closed):
    c = closed
    calls = []
    outgoing, finish = 901, "stop"

    def send(request):
        calls.append(json.loads(request.content))
        return response(
            {"intent": "offboarding", "questions": ["effective_date"]},
            outgoing=outgoing,
            finish=finish,
        )

    async def prepare():
        sid = await new(c)
        turn = dict(turn_key=str(uuid4()), expected_version=0, content="请查证可办理的信息")
        ok(await post(c, f"/{sid}/turns", turn))
        return f"/{sid}/runs", dict(turn_key=turn["turn_key"], expected_version=1)

    async with configured(c, run_model, ConfiguredModel, send) as model:
        listed = ok(await c["client"].get(BASE, headers=auth("emp")))
        assert listed["supports_thinking_mode"] is True
        assert listed["assistant_model"] == {"available": True, "reason": None}
        endpoint, body = await prepare()
        first = ok(await post(c, endpoint, {**body, "thinking_mode": "deep"}))
        assert first["status"] == "completed", first
        assert first["usage"]["output_tokens"] == 901
        assert len(calls) == 1 and calls[0]["max_tokens"] == 2048
        assert calls[0]["enable_thinking"] is True
        before = await budget(c, model)
        assert ok(await post(c, endpoint, {**body, "thinking_mode": "fast"})) == first
        assert await budget(c, model) == before

        for next_outgoing, next_finish, reason in [
            (2049, "stop", "assistant_usage_unverifiable_stop"),
            (901, "length", "model_protocol_invalid"),
        ]:
            outgoing, finish = next_outgoing, next_finish
            endpoint, body = await prepare()
            result = ok(await post(c, endpoint, {**body, "thinking_mode": "deep"}))
            assert result["status"] == "waiting", result
            assert result["result"]["decision"] is None
            assert result["result"]["reason"] == reason
        model.settings.assistant_round_usd = 0.000001
        endpoint, body = await prepare()
        denied = ok(await post(c, endpoint, {**body, "thinking_mode": "deep"}))
        assert denied["result"]["reason"] == "assistant_model_budget_exhausted"
        assert denied["usage"]["model_calls"] == 0 and len(calls) == 3


async def test_followup_cross_mode_replays_before_reservation_and_rechecks_facts(procurement):
    c = procurement
    sid, row = await submitted(c)
    rid = row["id"]
    calls = []

    def send(request):
        wire = json.loads(request.content)
        calls.append(wire)
        ctx = json.loads(wire["messages"][1]["content"])
        return response(
            dict(
                schema_version=1,
                state=ctx["facts"]["progress"]["state"],
                fact_version=ctx["fact_version"],
                message="按当前事实进入原办理流程核对。",
                next_action=ctx["facts"]["allowed_actions"][-1]["id"],
                **ctx["verified_counts"],
                evidence=["progress"],
            ),
            outgoing=901,
        )

    version = ok(await read(c, sid, rid))["fact_version"]

    async def explain(key, mode):
        return await c["client"].post(
            path(sid, rid) + "/explanations",
            headers={**auth("emp"), "Idempotency-Key": key},
            json={"fact_version": version, "thinking_mode": mode},
        )

    async with configured(c, followup_model, FollowupModel, send) as model:
        key = str(uuid4())
        first = ok(await explain(key, "deep"))
        assert first["mode"] == "model", first
        assert len(calls) == 1 and calls[0]["max_tokens"] == 2048
        before = await budget(c, model)

        def reservation_must_not_run(_):
            pytest.fail("readback must precede even a failing reservation")

        model.reservation = reservation_must_not_run
        assert ok(await explain(key, "fast")) == first
        old_key = str(uuid4())
        await sql(
            c,
            "INSERT INTO assistant_followup_explanations(session_id,explanation_key,"
            "request_kind,request_id,fact_version,status) "
            "VALUES(%s,%s,'approval',%s,%s,'running')",
            (sid, old_key, rid, version),
        )
        assert ok(await explain(old_key, "deep"))["reason"] == (
            "explanation_in_progress_or_interrupted"
        )
        ok(await decide(c, rid, row["plan_hash"], "procurement", "lead"))
        assert_error(await explain(key, "deep"), 409, "assistant_followup_action_stale")
        assert len(calls) == 1 and await budget(c, model) == before


async def test_submitted_deep_claim_blocks_concurrent_and_interrupted_rebilling(procurement):
    c = procurement
    sid, _ = await submitted(c)
    saved = ok(await c["client"].get(f"{BASE}/{sid}", headers=auth("emp")))
    body = dict(
        turn_key=str(uuid4()),
        expected_version=saved["version"],
        content="之前多买的一套不需要了，能退钱吗",
        thinking_mode="deep",
    )
    calls = []
    entered = asyncio.Event()

    async def send(request):
        calls.append(json.loads(request.content))
        entered.set()
        await asyncio.Event().wait()

    async with configured(c, aftercare_classifier_model, AftercareClassifier, send) as model:
        task = asyncio.create_task(post(c, f"/{sid}/turns", body))
        try:
            await asyncio.wait_for(entered.wait(), 10)
            claims = await sql(
                c,
                "SELECT input_hash,reserved_usd "
                "FROM assistant_aftercare_classifications WHERE session_id=%s",
                (sid,),
                rows=True,
            )
            assert claims[0]["input_hash"] == digest({**body, "facts": {}})
            assert claims[0]["reserved_usd"] > Decimal(0)
            assert calls[0]["max_tokens"] == 2048
            assert_error(
                await post(c, f"/{sid}/turns", {**body, "thinking_mode": "fast"}),
                409,
                "assistant_turn_key_payload_mismatch",
            )
            recovered = ok(await post(c, f"/{sid}/turns", body))
            assert not recovered["replayed"]
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert ok(await post(c, f"/{sid}/turns", body))["replayed"]
        assert len(calls) == 1
        assert await budget(c, model) == [{"reserved_usd": claims[0]["reserved_usd"]}]


async def test_intake_parent_snapshot_mode_is_local_and_expiry_is_unchanged(
    procurement, monkeypatch
):
    c = procurement
    tick = [100.0]
    monkeypatch.setattr(INTAKE_CACHE, "_clock", lambda: tick[0])
    INTAKE_CACHE.clear()
    calls = []
    content = "预算最高 31 块，给 emp 来 1 个持续集成工具，跑接口自动化回归用"
    next_text = "预算调到五十五元，数量改成两席"

    def send(request):
        body = json.loads(request.content)
        calls.append(body)
        ops = [
            dict(op="add_line", item_id="ci-seat", quantity=1, recipients=["emp"]),
            dict(op="set_draft_meta", purpose="接口自动化回归", budget_cents=3100),
        ]
        if len(calls) == 2:
            ops = [
                dict(op="update_line", target_line_id="L1", quantity=2),
                dict(op="set_draft_meta", budget_cents=5500),
            ]
        return response(
            {"schema_version": 2, "ops": ops}, outgoing=451 if body["enable_thinking"] else 100
        )

    async def intake(data):
        return await c["client"].post(INTAKE, headers=auth("emp"), json={"unified": True, **data})

    async with configured(c, interpreter_model, ProcurementInterpreterModel, send):
        first = ok(await intake({"content": content, "thinking_mode": "deep"}))
        assert first["status"] == "ready", first
        key = first["intake_key"]
        source = INTAKE_CACHE.get(c["tenant"], "emp", key, content=content)
        tick[0] += 5
        child = ok(await intake({"content": next_text, "intake_key": key, "thinking_mode": "fast"}))
        next_source = INTAKE_CACHE.get(c["tenant"], "emp", child["intake_key"], content=next_text)
        assert [r["max_tokens"] for r in calls] == [2048, 450]
        assert [r["enable_thinking"] for r in calls] == [True, False]
        assert next_source.parent_key == key and next_source.chain_id == source.chain_id
        assert next_source.texts == (content, next_text)
        assert INTAKE_CACHE.get(c["tenant"], "emp", key, content=content) == source
        assert INTAKE_CACHE.get(c["tenant"], "peer", key) is None
        sid = ok(
            await post(
                c,
                "",
                {
                    "business_type": "procurement",
                    "procurement_intake": {
                        "content": content,
                        "unified": True,
                        "intake_key": key,
                        "thinking_mode": "deep",
                    },
                },
            )
        )["id"]
        ok(
            await post(
                c,
                f"/{sid}/turns",
                dict(
                    turn_key=str(uuid4()),
                    expected_version=0,
                    content=content,
                    intake_key=key,
                    thinking_mode="fast",
                ),
            )
        )
        tick[0] = source.expires_at
        stale = await intake({"content": next_text, "intake_key": key, "thinking_mode": "deep"})
        expired = ok(stale)
        assert expired["status"] == "clarify" and expired["ask"]["type"] == "restart"
        assert INTAKE_CACHE.get(c["tenant"], "emp", child["intake_key"]) is not None
        assert len(calls) == 2
    INTAKE_CACHE.clear()
