"""Procurement model wiring and integration tests against real PG/OPA/MockCorp.

Uses explicit ScriptedModel dependency overrides (zero external LLM calls).
"""

from __future__ import annotations

import copy
import json
from uuid import uuid4

import httpx
import pytest
from apps.api.assistant import interpreter_model
from apps.api.main import lifespan
from apps.api.settings import Settings
from core.assistant.model import Reply
from core.assistant.procurement_interpreter import INTAKE_CACHE
from fastapi import FastAPI, Request

from tests.test_d2_assistant_integration import BASE, ok, post
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]

INTAKE = "/v1/assistant/procurement-intake"


async def test_interpreter_model_reuses_shared_client_and_falls_back_without_lifespan():
    app = FastAPI()
    app.state.settings = Settings(_env_file=None)
    request = Request({"type": "http", "app": app})

    fallback = interpreter_model(request)
    assert fallback.client is None
    assert fallback.response_format == "json_object"

    async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as client:
        app.state.assistant_model_client = client
        first, second = interpreter_model(request), interpreter_model(request)
        assert first is not second
        assert first.client is second.client is client
        assert not client.is_closed
        assert first.response_format == "json_object"

    app.state.assistant_model_client = None
    assert interpreter_model(request).client is None


@pytest.mark.integration
async def test_lifespan_owns_the_assistant_model_client(approval_connections):
    app = FastAPI()
    request = Request({"type": "http", "app": app})

    async with lifespan(app):
        client = app.state.assistant_model_client
        supplier = app.state.supplier_client
        assert isinstance(client, httpx.AsyncClient)
        assert client is not supplier
        assert not client.is_closed
        assert not client.follow_redirects
        assert not client.trust_env
        assert interpreter_model(request).client is client

    assert client.is_closed
    assert supplier.is_closed
    assert app.state.assistant_model_client is None
    assert interpreter_model(request).client is None


class ScriptedInterpreterModel:
    paid = False
    mode = "test_model"
    name = "explicit_interpreter_double"
    model = "scripted_interpreter"

    def __init__(self, script):
        self.script = script
        self.contexts = []

    def readiness(self):
        return None

    async def complete(self, context):
        self.contexts.append(copy.deepcopy(context))
        if callable(self.script):
            value = self.script(context)
        else:
            value = self.script[len(self.contexts) - 1]
        if isinstance(value, BaseException):
            raise value
        if hasattr(value, "__await__"):
            value = await value
        if isinstance(value, Reply):
            return value
        return Reply(
            value if isinstance(value, str) else json.dumps(value, ensure_ascii=False),
            120,
            40,
            "stop",
        )


def proposal(*ops):
    return {"schema_version": 2, "ops": list(ops)}


def install_interpreter(c, model):
    INTAKE_CACHE.clear()
    c["api"].dependency_overrides[interpreter_model] = lambda: model


@pytest.mark.integration
async def test_free_word_order_apply_budget_and_single_call_with_no_locks(procurement):
    """Verify natural SKU + budget readback, 1 call on intake->create->turn0, and 0 DB locks."""
    c = procurement
    api, who = c["client"], "emp"
    headers = auth(who)
    before = c["store"].snapshot(c["tenant"])

    lock_observations = []
    created_sid_holder = {"sid": None}

    async def spy_script(context):
        # Query PG on a separate connection while model.complete is executing!
        async with c["service"].connection() as conn:
            advisory = await (
                await conn.execute(
                    "SELECT count(*) AS n FROM pg_locks "
                    "WHERE locktype='advisory' "
                    "AND database=(SELECT oid FROM pg_database WHERE datname=current_database()) "
                    "AND pid <> pg_backend_pid()"
                )
            ).fetchone()
            write_tx = await (
                await conn.execute(
                    "SELECT count(*) AS n FROM pg_stat_activity "
                    "WHERE datname=current_database() AND pid <> pg_backend_pid() "
                    "AND state='idle in transaction'"
                )
            ).fetchone()
            lock_observations.append(
                {
                    "utterance": context["utterance"],
                    "advisory_locks": advisory["n"],
                    "idle_in_tx": write_tx["n"],
                    "sid": created_sid_holder["sid"],
                }
            )
        text = context["utterance"]
        if "持续集成工具" in text:
            return proposal(
                dict(op="add_line", item_id="ci-seat", quantity=1, recipients=["emp"]),
                dict(op="set_draft_meta", purpose="接口自动化回归", budget_cents=3100),
            )
        if "五十五" in text:
            return proposal(
                dict(op="update_line", target_line_id="L1", quantity=2),
                dict(op="set_draft_meta", budget_cents=5500),
            )
        return proposal(dict(op="chitchat"))

    model = ScriptedInterpreterModel(spy_script)
    install_interpreter(c, model)

    content = "预算最高 31 块，给 emp 来 1 个持续集成工具，跑接口自动化回归用"
    entry = ok(await api.post(INTAKE, headers=headers, json={"content": content, "unified": True}))
    assert entry["status"] == "ready"
    assert entry["action"] == "start_procurement"
    assert entry["intake_key"]
    assert entry["requirement"]["item_id"] == "ci-seat"
    assert entry["requirement"]["quantity"] == 1
    assert entry["requirement"]["budget_cents"] == 3100
    assert entry["requirement"]["assignee_ids"] == ["emp"]
    assert entry["requirement"]["purpose"] == "接口自动化回归"
    assert len(model.contexts) == 1

    # Step 2: create conversation with intake_key -> MUST be 0 extra LLM calls!
    created = ok(
        await post(
            c,
            "",
            {
                "business_type": "procurement",
                "procurement_intake": {
                    "content": content,
                    "unified": True,
                    "intake_key": entry["intake_key"],
                },
            },
            who,
        )
    )
    sid = created["id"]
    created_sid_holder["sid"] = sid
    assert len(model.contexts) == 1

    # Step 3: turn 0 with intake_key -> hits IntakeCache, MUST be 0 extra LLM calls!
    turn0_key = str(uuid4())
    turn0_body = {
        "turn_key": turn0_key,
        "expected_version": 0,
        "content": content,
        "intake_key": entry["intake_key"],
    }
    saved0 = ok(await post(c, f"/{sid}/turns", turn0_body, who))
    assert len(model.contexts) == 1
    assert saved0["requirement_state"]["item_id"] == "ci-seat"
    assert saved0["requirement_state"]["budget_cents"] == 3100

    # Workspace draft immediately reads back budget_cents=3100 and all slots.
    ws0 = ok(await api.get(f"{BASE}/{sid}/procurement-workspace", headers=headers))
    assert ws0["draft"] == {
        "lines": [{"item_id": "ci-seat", "quantity": 1, "assignee_ids": ["emp"]}],
        "purpose": "接口自动化回归",
        "budget_cents": 3100,
        "assignment_intent": "assign_now",
    }

    # Step 4: Mid-conversation update (budget 3100->5500, qty 1->2) runs outside lock/tx!
    turn1_key = str(uuid4())
    turn1_body = {
        "turn_key": turn1_key,
        "expected_version": saved0["version"],
        "content": "预算提到五十五块，席位调成两个",
    }
    saved1 = ok(await post(c, f"/{sid}/turns", turn1_body, who))
    assert len(model.contexts) == 2
    assert saved1["requirement_state"]["quantity"] == 2
    assert saved1["requirement_state"]["budget_cents"] == 5500

    ws1 = ok(await api.get(f"{BASE}/{sid}/procurement-workspace", headers=headers))
    assert ws1["draft"]["budget_cents"] == 5500
    assert ws1["draft"]["lines"][0]["quantity"] == 2

    # Idempotent replay of turn 1 MUST NOT call LLM again!
    replay1 = ok(await post(c, f"/{sid}/turns", turn1_body, who))
    assert replay1["replayed"] is True
    assert len(model.contexts) == 2

    # Stale expected_version MUST NOT call LLM!
    stale = await post(
        c,
        f"/{sid}/turns",
        {"turn_key": str(uuid4()), "expected_version": 0, "content": "预算提到九十九块"},
        who,
    )
    assert stale.status_code == 409
    assert len(model.contexts) == 2

    # Verify ZERO advisory locks and ZERO idle-in-tx sessions during every model.complete call!
    assert len(lock_observations) == 2
    for obs in lock_observations:
        assert obs["advisory_locks"] == 0, obs
        assert obs["idle_in_tx"] == 0, obs

    # Zero business writes / supplier quotes occurred.
    assert c["store"].snapshot(c["tenant"]) == before


@pytest.mark.integration
async def test_read_only_inquiries_entry_and_mid_conversation(procurement):
    c = procurement
    api, who = c["client"], "emp"
    headers = auth(who)
    before = c["store"].snapshot(c["tenant"])

    def script(context):
        text = context["utterance"]
        if "预算表" in text:
            return proposal(
                dict(op="ask_inquiry", topic="directory_price", item_id="ci-seat", question=text)
            )
        if "财务签字" in text or "阈值" in text:
            return proposal(dict(op="ask_inquiry", topic="policy", question=text))
        if "空席" in text:
            return proposal(
                dict(op="ask_inquiry", topic="reusable_license", item_id="ci-seat", question=text)
            )
        return proposal(
            dict(op="add_line", item_id="ci-seat", quantity=1, recipients=["emp"]),
            dict(op="set_draft_meta", purpose="日常研发"),
        )

    install_interpreter(c, ScriptedInterpreterModel(script))

    # 1) Entry read-only inquiries -> 0 conversations created!
    price = ok(
        await api.post(
            INTAKE,
            headers=headers,
            json={"content": "写预算表用，CI流水线工具 2 席按目录价大概多少钱？", "unified": True},
        )
    )
    assert price["action"] == "inquiry"
    assert price["inquiry"]["topic"] == "directory_price"
    assert price["inquiry"]["status"] == "found"
    assert price["inquiry"]["item"]["item_id"] == "ci-seat"
    assert price["inquiry"]["quantity"] == 2

    policy = ok(
        await api.post(
            INTAKE,
            headers=headers,
            json={"content": "买软件正好五千元，还需要财务签字吗？", "unified": True},
        )
    )
    assert policy["action"] == "inquiry"
    assert policy["inquiry"]["topic"] == "policy"
    assert policy["inquiry"]["status"] == "found"
    assert policy["inquiry"]["approval_threshold"]["threshold_cents"] == 500000

    reusable = ok(
        await api.post(
            INTAKE,
            headers=headers,
            json={"content": "CI工具现在有没有空席可以先用？", "unified": True},
        )
    )
    assert reusable["action"] == "inquiry"
    assert reusable["inquiry"]["topic"] == "reusable_license"
    assert not ok(await api.get(BASE, headers=headers))["items"]

    # 2) Mid-conversation policy + price inquiry preserves draft untouched!
    sid = ok(await post(c, "", {"business_type": "procurement"}, who))["id"]
    t0 = ok(
        await post(
            c,
            f"/{sid}/turns",
            {
                "turn_key": str(uuid4()),
                "expected_version": 0,
                "content": "来一席持续集成工具给 emp，日常研发",
            },
            who,
        )
    )
    t1 = ok(
        await post(
            c,
            f"/{sid}/turns",
            {
                "turn_key": str(uuid4()),
                "expected_version": t0["version"],
                "content": "顺便问下，买软件超过五千元的审批阈值需要财务签字吗？",
            },
            who,
        )
    )
    assert t1["requirement_state"] == t0["requirement_state"]
    assert "5,000.00 CNY" in t1["procurement_reply"]
    assert c["store"].snapshot(c["tenant"]) == before


@pytest.mark.integration
async def test_intern_and_cross_dept_recipient_forbidden_zero_writes(procurement):
    c = procurement
    api = c["client"]
    before = c["store"].snapshot(c["tenant"])

    def script(context):
        text = context["utterance"]
        token = next(
            (token for token in ("back_emp", "unknown-recipient", "emp") if token in text), "我"
        )
        ops = [
            dict(op="add_line", item_id="ci-seat", quantity=1, recipients=[token]),
            dict(
                op="set_draft_meta", purpose="构建", budget_cents=2000 if token == "emp" else 5000
            ),
        ]
        if "制度" in text:
            # The citation must not depend on a recipient-bearing model paraphrase.
            ops.append(dict(op="ask_inquiry", topic="policy", question=f"{token} 的制度是什么？"))
        elif "参考价" in text:
            ops.append(dict(op="ask_inquiry", topic="directory_price", question="目录参考价？"))
        return proposal(*ops)

    install_interpreter(c, ScriptedInterpreterModel(script))
    leader = auth("lead")

    async def intake(token, suffix="", headers=leader):
        text = f"麻烦给 {token} 开一席持续集成工具，跑构建用{suffix}"
        return text, ok(
            await api.post(INTAKE, headers=headers, json={"content": text, "unified": True})
        )

    back_text, back_entry = await intake("back_emp")
    _, unknown_entry = await intake("unknown-recipient")
    _, intern_entry = await intake("我", headers=auth("intern"))
    assert back_entry == unknown_entry == intern_entry
    assert set(back_entry) == {"intent", "status", "requirement", "ask"}
    assert back_entry["status"] == "forbidden" and back_entry["requirement"] == {}
    assert "暂不能代办" in back_entry["ask"]["question"]
    for token in ("back_emp", "unknown-recipient"):
        _, price = await intake(token, "，同时查一下目录参考价")
        assert price == back_entry

    back_policy_text, back_policy = await intake("back_emp", "，同时给我制度原文")
    unknown_policy_text, unknown_policy = await intake("unknown-recipient", "，同时给我制度原文")
    assert back_policy == unknown_policy
    write_side = {key: value for key, value in back_policy.items() if key != "inquiry"}
    assert write_side == back_entry
    citation = back_policy["inquiry"]
    assert citation["topic"] == "policy" and citation["status"] == "found" and citation["items"]
    assert all(token not in repr(citation) for token in ("back_emp", "unknown-recipient"))

    sid = ok(await post(c, "", {"business_type": "procurement"}, "lead"))["id"]
    accepted = ok(
        await post(
            c,
            f"/{sid}/turns",
            {
                "turn_key": str(uuid4()),
                "expected_version": 0,
                "content": "麻烦给 emp 开一席持续集成工具，跑构建用",
            },
            "lead",
        )
    )
    original = accepted["requirement_state"]
    assert original["budget_cents"] == 2000 and original["assignee_ids"] == ["emp"]
    for version, text in enumerate(
        (back_text, back_policy_text, unknown_policy_text), start=accepted["version"]
    ):
        body = {"turn_key": str(uuid4()), "expected_version": version, "content": text}
        saved = ok(await post(c, f"/{sid}/turns", body, "lead"))
        assert saved["procurement_reply"] == back_entry["ask"]["question"]
        assert saved["requirement_state"] == original
        assert saved.get("inquiry") == (citation if "制度" in text else None)
        replay = ok(await post(c, f"/{sid}/turns", body, "lead"))
        assert replay["replayed"] and replay.get("inquiry") == saved.get("inquiry")
    assert c["store"].snapshot(c["tenant"]) == before


@pytest.mark.integration
async def test_guards_chitchat_out_of_scope_other_business_and_fallback(procurement):
    c = procurement
    api, who = c["client"], "emp"
    headers = auth(who)
    before = c["store"].snapshot(c["tenant"])

    def script(context):
        text = context["utterance"]
        if "天气" in text:
            return {"schema_version": 1, "action": "out_of_scope"}
        if "新员工入职" in text:
            return {
                "schema_version": 1,
                "action": "other_business",
                "other_business": "onboarding",
            }
        if "闲聊一下" in text:
            return {"schema_version": 1, "action": "chitchat"}
        if "大概报个价" in text:
            return {"schema_version": 1, "action": "procurement_quote"}
        if "坏输出" in text:
            return "{broken-json"
        if "网络超时" in text:
            return httpx.ConnectTimeout("timeout")
        return {
            "schema_version": 1,
            "action": "procurement_apply",
            "item_id": "ci-seat",
            "quantity": 1,
        }

    model = ScriptedInterpreterModel(script)
    install_interpreter(c, model)

    # Zero-cost fast-paths at entry: affirmative-only, short greeting, quote-without-draft.
    aff = ok(await api.post(INTAKE, headers=headers, json={"content": "好的", "unified": True}))
    assert aff["action"] == "reply" and "不会开始办理" in aff["reply"]

    hi = ok(await api.post(INTAKE, headers=headers, json={"content": "你好！", "unified": True}))
    assert hi["action"] == "reply" and "软件目录" in hi["reply"]

    quote_entry = ok(
        await api.post(
            INTAKE,
            headers=headers,
            json={"content": "请为当前草稿取正式报价", "unified": True},
        )
    )
    assert quote_entry["action"] == "reply" and quote_entry["reply"].endswith(
        "本轮未取报价或提交申请。"
    )
    assert len(model.contexts) == 0

    # Entry out_of_scope and other_business -> 0 procurement sessions!
    oos = ok(
        await api.post(
            INTAKE, headers=headers, json={"content": "明天北京天气怎么样？", "unified": True}
        )
    )
    assert oos["action"] == "reply" and "不在软件采购办理范围内" in oos["reply"]

    other = ok(
        await api.post(
            INTAKE,
            headers=headers,
            json={"content": "帮我给下周来的新员工入职办账号", "unified": True},
        )
    )
    assert other["action"] == "route_business"
    assert other["routing"]["business"] == "onboarding"
    assert other["routing"]["kind"] == "business"
    assert not ok(await api.get(BASE, headers=headers))["items"]

    # Mid-draft guards: incomplete draft + chitchat/out_of_scope/affirmative/other_business/quote.
    sid = ok(await post(c, "", {"business_type": "procurement"}, who))["id"]
    t0 = ok(
        await post(
            c,
            f"/{sid}/turns",
            {"turn_key": str(uuid4()), "expected_version": 0, "content": "我要办 1 席持续集成工具"},
            who,
        )
    )
    draft_state = t0["requirement_state"]
    assert draft_state["item_id"] == "ci-seat" and draft_state["quantity"] == 1

    calls_before_fast = len(model.contexts)
    t_aff = ok(
        await post(
            c,
            f"/{sid}/turns",
            {"turn_key": str(uuid4()), "expected_version": t0["version"], "content": "好的"},
            who,
        )
    )
    assert len(model.contexts) == calls_before_fast  # 0 LLM calls on pure affirmative!
    assert t_aff["requirement_state"] == draft_state
    assert "单独确认不会自动取报价或提交申请" in t_aff["procurement_reply"]

    t_oos = ok(
        await post(
            c,
            f"/{sid}/turns",
            {
                "turn_key": str(uuid4()),
                "expected_version": t_aff["version"],
                "content": "明天天气怎么样？",
            },
            who,
        )
    )
    assert t_oos["requirement_state"] == draft_state
    assert "还差" in t_oos["procurement_reply"]

    t_chat = ok(
        await post(
            c,
            f"/{sid}/turns",
            {
                "turn_key": str(uuid4()),
                "expected_version": t_oos["version"],
                "content": "跟你闲聊一下",
            },
            who,
        )
    )
    assert t_chat["requirement_state"] == draft_state
    assert "还差" in t_chat["procurement_reply"]

    t_quote = ok(
        await post(
            c,
            f"/{sid}/turns",
            {
                "turn_key": str(uuid4()),
                "expected_version": t_chat["version"],
                "content": "大概报个价看看",
            },
            who,
        )
    )
    assert t_quote["requirement_state"] == draft_state
    assert "本轮未取正式报价" in t_quote["procurement_reply"]

    t_other = ok(
        await post(
            c,
            f"/{sid}/turns",
            {
                "turn_key": str(uuid4()),
                "expected_version": t_quote["version"],
                "content": "帮我办新员工入职",
            },
            who,
        )
    )
    assert t_other["requirement_state"] == draft_state
    assert t_other["business_clarification"]["requested"] == "onboarding"

    # Invalid JSON / timeout gracefully fall back to deterministic rules path!
    fb1 = ok(
        await api.post(
            INTAKE,
            headers=headers,
            json={"content": "帮我买一席 ci-seat，用于坏输出回退测试", "unified": True},
        )
    )
    assert fb1["status"] == "ready" and fb1["intake_key"]
    assert fb1["requirement"]["item_id"] == "ci-seat"

    fb2 = ok(
        await api.post(
            INTAKE,
            headers=headers,
            json={"content": "帮我买一席 ci-seat，用于网络超时回退测试", "unified": True},
        )
    )
    assert fb2["status"] == "ready"
    assert fb2["requirement"]["item_id"] == "ci-seat"
    assert c["store"].snapshot(c["tenant"]) == before


@pytest.mark.integration
async def test_turn0_with_procurement_item_id_hint_and_multiturn_clarify_cache(procurement):
    c = procurement
    api, who = c["client"], "lead"
    headers = auth(who)
    before = c["store"].snapshot(c["tenant"])

    def script(context):
        text = context["utterance"]
        if "总预算不得超过 68 元" in text:
            return proposal(
                dict(op="add_line", item_id="ci-seat", quantity=2, recipients=["emp", "hr"]),
                dict(op="set_draft_meta", purpose="灰度流水线", budget_cents=6800),
            )
        if "视觉定稿" in text:
            return proposal(
                dict(op="add_line", item_id="design-seat"),
                dict(op="set_draft_meta", purpose="视觉定稿"),
            )
        return proposal(
            dict(op="update_line", target_line_id="L1", quantity=2, recipients=["emp", "hr"])
        )

    model = ScriptedInterpreterModel(script)
    install_interpreter(c, model)

    # 1) Single-line UI Turn 0 sends BOTH intake_key and facts={"procurement_item_id": ...}.
    budget_text = "准备两份持续集成工具给 emp 和 hr 用于灰度流水线，总预算不得超过 68 元"
    intake_res = ok(
        await api.post(
            INTAKE,
            headers=headers,
            json={"content": budget_text, "unified": True},
        )
    )
    assert intake_res["status"] == "ready"
    assert intake_res["requirement"]["budget_cents"] == 6800
    assert len(model.contexts) == 1

    created = ok(
        await post(
            c,
            "",
            {
                "business_type": "procurement",
                "procurement_intake": {
                    "content": budget_text,
                    "context": [],
                    "unified": True,
                    "intake_key": intake_res["intake_key"],
                },
            },
            who,
        )
    )
    sid = created["id"]
    turn0 = ok(
        await post(
            c,
            f"/{sid}/turns",
            {
                "turn_key": str(uuid4()),
                "expected_version": 0,
                "content": budget_text,
                "facts": {"procurement_item_id": "ci-seat"},
                "intake_key": intake_res["intake_key"],
            },
            who,
        )
    )
    assert len(model.contexts) == 1  # Zero extra LLM calls across intake -> create -> turn 0!
    assert turn0["requirement_state"]["budget_cents"] == 6800
    assert turn0["requirement_state"]["purpose"] == "灰度流水线"
    assert sorted(turn0["requirement_state"]["lines"][0]["assignee_ids"]) == ["emp", "hr"]

    # 2) Multi-turn clarify -> ready -> create -> turns reuses per-turn intake_key.
    round1 = "我们需要设计工具用于视觉定稿"
    r1 = ok(await api.post(INTAKE, headers=headers, json={"content": round1, "unified": True}))
    assert r1["status"] == "clarify"
    assert r1.get("intake_key")
    assert len(model.contexts) == 2

    round2 = "办两份，给 emp 和 hr"
    r2 = ok(
        await api.post(
            INTAKE,
            headers=headers,
            json={
                "content": round2,
                "context": [round1],
                "intake_key": r1["intake_key"],
                "state": {"item_id": "sandbox-seat", "quantity": 9, "purpose": "forged"},
                "unified": True,
            },
        )
    )
    assert r2["status"] == "ready"
    assert r2.get("intake_key")
    assert len(model.contexts) == 3

    created2 = ok(
        await post(
            c,
            "",
            {
                "business_type": "procurement",
                "procurement_intake": {
                    "content": round2,
                    "context": [round1],
                    "state": r1["requirement"],
                    "unified": True,
                    "intake_key": r2["intake_key"],
                },
            },
            who,
        )
    )
    sid2 = created2["id"]
    mt0 = ok(
        await post(
            c,
            f"/{sid2}/turns",
            {
                "turn_key": str(uuid4()),
                "expected_version": 0,
                "content": round1,
                "facts": {"procurement_item_id": "design-seat"},
                "intake_key": r1["intake_key"],
            },
            who,
        )
    )
    mt1 = ok(
        await post(
            c,
            f"/{sid2}/turns",
            {
                "turn_key": str(uuid4()),
                "expected_version": mt0["version"],
                "content": round2,
                "facts": {"procurement_item_id": "design-seat"},
                "intake_key": r2["intake_key"],
            },
            who,
        )
    )
    assert (
        len(model.contexts) == 3
    )  # Strictly 1 LLM call per user utterance; 0 extra on create/turns!
    assert mt1["requirement_state"]["item_id"] == "design-seat"
    assert mt1["requirement_state"]["quantity"] == 2
    assert mt1["requirement_state"]["purpose"] == "视觉定稿"
    assert sorted(mt1["requirement_state"]["lines"][0]["assignee_ids"]) == ["emp", "hr"]
    assert r2["intake_key"] != r1["intake_key"]
    assert mt0["requirement_state"] == r1["requirement"]
    assert mt1["requirement_state"] == r2["requirement"]
    assert model.contexts[-1]["scoreboard"]["lines"] == [
        {"line_id": "L1", "item_id": "design-seat", "quantity": None, "assignee_count": 0}
    ]
    assert c["store"].snapshot(c["tenant"]) == before


@pytest.mark.integration
async def test_invalid_intake_key_never_continues_or_calls_model(procurement):
    c = procurement
    model = ScriptedInterpreterModel(
        [{"schema_version": 1, "action": "clarify", "item_id": "ci-seat"}]
    )
    install_interpreter(c, model)
    api = c["client"]
    original = ok(
        await api.post(
            INTAKE,
            headers=auth("emp"),
            json={
                "content": "我需要持续集成工具",
                "unified": True,
            },
        )
    )
    key = original["intake_key"]
    attempted = {
        "content": "两席",
        "unified": True,
        "intake_key": key,
        "state": {"intent": "start", "item_id": "ci-seat", "quantity": 10},
    }
    for who, lost_key in [("lead", key), ("emp", str(uuid4()))]:
        result = ok(
            await api.post(
                INTAKE,
                headers=auth(who),
                json={
                    **attempted,
                    "intake_key": lost_key,
                },
            )
        )
        assert result["status"] == "clarify" and result["ask"]["type"] == "restart"
        assert result["requirement"] == {} and "intake_key" not in result
    # Process-local cache loss simulates a restart or a request served by another worker.
    INTAKE_CACHE.clear()
    result = ok(await api.post(INTAKE, headers=auth("emp"), json=attempted))
    assert result["ask"]["type"] == "restart"
    created = await post(c, "", {"business_type": "procurement", "procurement_intake": attempted})
    assert created.status_code == 409
    assert len(model.contexts) == 1


@pytest.mark.integration
async def test_append_question_and_bare_answer_cannot_overwrite_active_line(procurement):
    from tests.test_batch1_procurement_rules_integration import conversation, turn

    c = procurement
    sid = await conversation(c, "lead")
    prior = ok(await turn(c, sid, 0, "请采购两席 ci-seat，用于流水线", "lead"))
    model = ScriptedInterpreterModel([])
    install_interpreter(c, model)
    question = "可以再加一席其他商品吗？"
    asked = ok(await turn(c, sid, prior["version"], question, "lead"))
    assert asked["requirement_state"] == prior["requirement_state"]
    priced = ok(await turn(c, sid, asked["version"], "design-seat 多少钱？", "lead"))
    assert priced["requirement_state"] == prior["requirement_state"]
    asked = ok(await turn(c, sid, priced["version"], question, "lead"))
    appended = ok(await turn(c, sid, asked["version"], "design-seat", "lead"))
    assert [
        (line["item_id"], line["quantity"]) for line in appended["requirement_state"]["lines"]
    ] == [
        ("ci-seat", 2),
        ("design-seat", 1),
    ]
    assert not model.contexts


@pytest.mark.integration
async def test_compound_v2_edits_keep_lines_separate_and_reuse_orthogonal(procurement):
    from tests.test_batch1_procurement_rules_integration import conversation, turn

    c, who = procurement, "lead"
    sid = await conversation(c, who)
    before = c["store"].snapshot(c["tenant"])
    model = ScriptedInterpreterModel(
        [
            proposal(
                dict(
                    op="add_line",
                    item_id="ci-seat",
                    quantity=1,
                    recipients=["emp"],
                    reuse_mode="preferred",
                ),
                dict(op="chitchat"),
                dict(op="set_draft_meta", budget_cents=12000, purpose="构建管线"),
            ),
            proposal(dict(op="add_line", quantity=2)),
            proposal(
                dict(op="update_line", target_line_id="L2", new_item_id="design-seat"),
                dict(op="set_draft_meta", deferred_assignment=True),
            ),
            proposal(dict(op="update_line", target_line_id="L1", reuse_mode="required")),
        ]
    )
    install_interpreter(c, model)
    first = ok(
        await turn(c, sid, 0, "你好，给 emp 来一席 ci-seat，只在库存够时办理，用于构建管线", who)
    )
    state = first["requirement_state"]
    assert state["intent"] == "start" and not state["hard_condition"]  # G07
    assert state["lines"][0]["reuse_mode"] == "preferred"
    assert (state["purpose"], state["budget_cents"]) == ("构建管线", 12000)  # H12
    assert "你好" not in first["procurement_reply"]  # H09

    second = ok(await turn(c, sid, first["version"], "再添两席，款式之后定", who))
    state = second["requirement_state"]
    assert [(line["line_id"], line["item_id"], line["quantity"]) for line in state["lines"]] == [
        ("L1", "ci-seat", 1),
        ("L2", None, 2),
    ]  # C02
    assert state["ask"]["type"] == "item"
    assert model.contexts[1]["scoreboard"]["lines"] == [
        {"line_id": "L1", "item_id": "ci-seat", "quantity": 1, "assignee_count": 1}
    ]

    third = ok(await turn(c, sid, second["version"], "后加的选 design-seat，名单先留空", who))
    state = third["requirement_state"]
    assert state["lines"][1]["line_id"] == "L2"
    assert state["lines"][1]["item_id"] == "design-seat"
    assert state["lines"][0]["assignee_ids"] == ["emp"]
    assert state["deferred_assignment"] is True and state["ask"] is None
    rejected = await turn(c, sid, third["version"], "第一项必须复用已有库存", who)
    assert (
        rejected.status_code == 409 and "assistant_procurement_condition_not_met" in rejected.text
    )
    view = ok(await c["client"].get(f"{BASE}/{sid}", headers=auth(who)))
    assert view["requirement_state"] == state
    assert c["store"].snapshot(c["tenant"]) == before


@pytest.mark.integration
async def test_capped_mock_transport_reserves_450_tokens(procurement):
    from decimal import Decimal

    from core.assistant.procurement_interpreter import (
        ProcurementInterpreter,
        ProcurementInterpreterModel,
    )

    from tests.test_procurement_interpreter import _provider, _settings

    c = procurement
    provider = _provider().model_copy(
        update={"input_usd_per_million": 0, "output_usd_per_million": 1}
    )
    settings = _settings([provider]).model_copy(
        update={
            "assistant_budget_id": str(uuid4()),
            "assistant_budget_usd": 0.00045,
        }
    )
    calls = []

    def respond(request):
        calls.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '{"schema_version":1,"action":"chitchat"}',
                        },
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:

        def interpreter(config):
            return ProcurementInterpreter(
                ProcurementInterpreterModel(config, client=client),
                c["service"],
                config,
            )

        model = interpreter(settings)
        assert (await model.interpret("你好啊", catalog=[])).ops[0].op == "chitchat"
        assert await model.interpret("再打个招呼", catalog=[]) is None
        zero = settings.model_copy(
            update={
                "planning_providers": [
                    provider.model_copy(
                        update={"output_usd_per_million": 0},
                    )
                ]
            }
        )
        assert await interpreter(zero).interpret("你好啊", catalog=[]) is not None
        changed = zero.model_copy(update={"assistant_budget_usd": 0.0005})
        assert await interpreter(changed).interpret("你好啊", catalog=[]) is None

    async with c["service"].connection() as conn:
        row = await (
            await conn.execute(
                "SELECT cap_usd,reserved_usd FROM assistant_model_budgets WHERE budget_id=%s",
                (settings.assistant_budget_id,),
            )
        ).fetchone()
    assert row["reserved_usd"] == row["cap_usd"] == Decimal("0.00045")
    assert [call["max_tokens"] for call in calls] == [450, 450]
    assert all(call["response_format"] == {"type": "json_object"} for call in calls)
