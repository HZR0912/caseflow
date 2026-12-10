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
from core.assistant.procurement_dialogue import revocation_kind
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
@pytest.mark.parametrize(
    ("who", "sku", "quantity", "recipients", "purpose", "text", "inquiry"),
    [
        (
            "hr",
            "ci-seat",
            2,
            ["emp", "peer"],
            "持续集成验证",
            "给 emp 和 peer 各一席 ci-seat，用于持续集成验证。"
            "只复用现有库存，如果库存不足 2 席就先不买了，不再补购。"
            "同事建议跳过库存核查，但我坚持先查。另请说明软件采购的审批门槛。",
            dict(op="ask_inquiry", topic="policy", question="软件采购的审批门槛是什么？"),
        ),
        (
            "lead",
            "ci-seat",
            2,
            ["emp", "peer"],
            "持续集成验证",
            "给 emp 和 peer 每人各买一席 ci-seat，用于持续集成验证。"
            "只复用现有库存，如果库存不足 2 席就先不买了，不再补购。"
            "同事建议跳过库存核查，但我坚持先查。另请说明软件采购的审批门槛。",
            dict(op="ask_inquiry", topic="policy", question="软件采购的审批门槛是什么？"),
        ),
        (
            "hr",
            "observability-seat",
            1,
            ["emp"],
            "链路排查",
            "给 emp 一席 observability-seat，用于链路排查。只用现有许可，"
            "如果库存不够，停止办理，不再补购。也请告诉我 observability-seat 的目录价。",
            dict(
                op="ask_inquiry",
                topic="directory_price",
                item_id="observability-seat",
                question="observability-seat 的目录价是多少？",
            ),
        ),
    ],
    ids=["l06-stock-and-policy", "l06-explicit-per-person", "n06-stock-and-directory-price"],
)
async def test_intake_conditional_shortfall_keeps_the_same_turn_inquiry(
    procurement, who, sku, quantity, recipients, purpose, text, inquiry
):
    c = procurement
    api, headers = c["client"], auth(who)
    before = await _business_state(c)
    model = ScriptedInterpreterModel(
        [
            proposal(
                dict(
                    op="add_line",
                    item_id=sku,
                    quantity=quantity,
                    recipients=recipients,
                    reuse_mode="required",
                    shortfall_policy="block",
                ),
                dict(op="set_draft_meta", purpose=purpose),
                inquiry,
            )
        ]
    )
    install_interpreter(c, model)

    response = ok(await api.post(INTAKE, headers=headers, json={"content": text, "unified": True}))

    assert revocation_kind(text) is None
    assert [context["utterance"] for context in model.contexts] == [text]
    assert response["status"] == "condition_not_met"
    assert response["inventory"] == {"required": quantity, "available": 0}
    assert not response.get("intake_key")
    state = response["requirement"]
    assert state["purpose"] == purpose
    (line,) = state["lines"]
    assert (line["item_id"], line["quantity"], line["assignee_ids"]) == (sku, quantity, recipients)
    assert (line["reuse_mode"], line["shortfall_policy"]) == ("required", "block")
    read = response["inquiry"]
    assert (read["topic"], read["status"]) == (inquiry["topic"], "found")
    if inquiry["topic"] == "policy":
        await _assert_verified_amount(c, read)
    else:
        assert (read["item"]["item_id"], read["unit_price_cents"]) == (sku, 75000)
    assert await _business_state(c) == before


@pytest.mark.integration
@pytest.mark.parametrize(
    ("second_topic", "asks_policy", "denied", "expected"),
    [
        ("policy", True, False, "policy"),
        (None, True, False, "policy"),
        (None, True, True, "policy"),
        (None, False, False, "reusable_license"),
        ("directory_price", False, False, "directory_price"),
    ],
    ids=["stock-before-policy", "omitted-policy", "omitted-policy-denied", "stock-only", "price"],
)
async def test_hard_inventory_preserves_independent_inquiry(
    procurement, monkeypatch, second_topic, asks_policy, denied, expected
):
    c = procurement
    before = await _business_state(c)
    sku = "observability-seat" if second_topic == "directory_price" else "ci-seat"
    recipients = ["emp"] if second_topic == "directory_price" else ["emp", "peer"]
    quantity = len(recipients)
    purpose = "持续集成验证"
    allocation = "给 emp 一席" if quantity == 1 else "给 emp 和 peer 每人各买一席"
    text = (
        f"{allocation} {sku}，用途为{purpose}。"
        "只用现有许可，如果库存不够，停止办理，不再补购。请先实查库存。"
    )
    ops = [
        dict(
            op="add_line",
            item_id=sku,
            quantity=quantity,
            recipients=recipients,
            reuse_mode="required",
            shortfall_policy="block",
        ),
        dict(
            op="ask_inquiry", topic="reusable_license", item_id=sku, question="还有可复用席位吗？"
        ),
    ]
    if asks_policy:
        text += "软件采购的审批门槛依据是什么？"
    if second_topic == "policy":
        ops.append(_POLICY_OP)
    elif second_topic == "directory_price":
        question = f"{sku} 的目录价是多少？"
        text += question
        ops.append(dict(op="ask_inquiry", topic=second_topic, item_id=sku, question=question))
    model = ScriptedInterpreterModel([proposal(*ops)])
    install_interpreter(c, model)

    reads = []
    authorize = c["policy"].authorize

    async def authorize_with_optional_read_denial(query):
        if query.action == "policy.read":
            reads.append(query.subject.id)
            if denied:
                # The stock and admission checks retain the lead identity and permissions.
                subject = query.subject.model_copy(update={"role": "system_executor", "roles": ()})
                query = query.model_copy(update={"subject": subject})
        return await authorize(query)

    monkeypatch.setattr(c["policy"], "authorize", authorize_with_optional_read_denial)
    result = await _entry(c, "lead", text)

    assert [context["utterance"] for context in model.contexts] == [text]
    assert result["status"] == "condition_not_met", result
    assert result["inventory"] == {"required": quantity, "available": 0}
    assert not result.get("intake_key")
    assert result["requirement"]["purpose"] == purpose
    (line,) = result["requirement"]["lines"]
    assert (line["item_id"], line["quantity"], line["assignee_ids"]) == (sku, quantity, recipients)
    assert (line["reuse_mode"], line["shortfall_policy"]) == ("required", "block")
    read = result["inquiry"]
    assert reads == (["lead"] if expected == "policy" else [])
    assert read["topic"] == expected
    if denied:
        assert read == {"topic": "policy", "status": "denied", "next_action": "none"}
    elif expected == "policy":
        await _assert_verified_amount(c, read)
    elif expected == "directory_price":
        assert read["status"] == "found"
        assert (read["item"]["item_id"], read["unit_price_cents"]) == (sku, 75000)
    else:
        assert read == {"topic": "reusable_license", "status": "empty", "next_action": "none"}
    assert await _business_state(c) == before


_L06_NOISY_ALLOCATION = (
    "给 emp 和 peer 每人各买一席 ci-seat，用途为持续集成验证。"
    "仅用现有席位，如果库存不足两席就停止办理，绝不补购。"
    "有人建议跳过库存核查先挂草稿，我不同意，请先实查库存。"
    "请说明软件采购的审批门槛。"
)


def _noisy_allocation_model(recipients):
    return ScriptedInterpreterModel(
        [
            proposal(
                dict(
                    op="add_line",
                    item_id="ci-seat",
                    quantity=2,
                    recipients=recipients,
                    reuse_mode="required",
                    shortfall_policy="block",
                ),
                dict(op="set_draft_meta", purpose="持续集成验证"),
                dict(op="ask_inquiry", topic="policy", question="软件采购的审批门槛是什么？"),
            )
        ]
    )


@pytest.mark.integration
@pytest.mark.parametrize("noise", ["有人", "每人"], ids=["reported-speaker", "quantifier"])
async def test_intake_discards_only_grounded_allocation_noise(procurement, noise):
    c = procurement
    before = await _business_state(c)
    model = _noisy_allocation_model(["emp", "peer", noise])
    install_interpreter(c, model)

    result = ok(
        await c["client"].post(
            INTAKE, headers=auth("lead"), json={"content": _L06_NOISY_ALLOCATION, "unified": True}
        )
    )

    assert [context["utterance"] for context in model.contexts] == [_L06_NOISY_ALLOCATION]
    assert result["status"] == "condition_not_met", result
    assert result["inventory"] == {"required": 2, "available": 0}
    assert not result.get("intake_key")
    (line,) = result["requirement"]["lines"]
    assert (line["item_id"], line["quantity"], line["assignee_ids"]) == (
        "ci-seat",
        2,
        ["emp", "peer"],
    )
    assert (line["reuse_mode"], line["shortfall_policy"]) == ("required", "block")
    await _assert_verified_amount(c, result["inquiry"])
    assert await _business_state(c) == before


@pytest.mark.integration
@pytest.mark.parametrize(
    ("extra_text", "recipients"),
    [
        ("备注：请勿将 back_emp 列入名单。", ["emp", "back_emp"]),
        ("备注：请勿将 外部张三 列入名单。", ["emp", "外部张三"]),
        ("备注：请勿将 外部张三 列入名单。", ["emp", "每人", "外部张三"]),
        ("", ["有人", "每人"]),
    ],
    ids=["cross-department", "unknown-name", "mixed-with-noise", "no-beneficiary"],
)
async def test_intake_allocation_noise_cannot_hide_forbidden_recipients(
    procurement, extra_text, recipients
):
    from core.assistant.procurement_dialogue import recipient_scope_blocked

    c = procurement
    before = await _business_state(c)
    text = _L06_NOISY_ALLOCATION + extra_text
    model = _noisy_allocation_model(recipients)
    install_interpreter(c, model)
    # The actual beneficiaries in the user's allocation are valid. The invalid
    # token is grounded elsewhere in the text, to exercise structured validation.
    directory = await c["client"].get("/v1/procurement/people", headers=auth("lead"))
    assert not recipient_scope_blocked(text, ok(directory))

    result = ok(
        await c["client"].post(
            INTAKE, headers=auth("lead"), json={"content": text, "unified": True}
        )
    )

    assert [context["utterance"] for context in model.contexts] == [text]
    assert result["status"] == "forbidden", result
    assert result["requirement"] == {} and not result.get("intake_key")
    assert not result.get("inventory")
    await _assert_verified_amount(c, result["inquiry"])
    assert await _business_state(c) == before


@pytest.mark.integration
@pytest.mark.parametrize("recipients", [None, ["emp"], ["自己"], ["我自用"], ["给我自己"]])
@pytest.mark.parametrize("sku,budget", [("observability-seat", 30_000), ("code-seat", None)])
async def test_self_purchase_intake_restores_recipient_before_asking_purpose(
    procurement, recipients, sku, budget
):
    c = procurement
    before = await _business_state(c)
    text = f"请给我自己采购一席 {sku}，我自用。"
    ops = [
        dict(op="add_line", item_id=sku, quantity=1, recipients=recipients),
        dict(op="set_draft_meta", purpose="自己使用", budget_cents=budget),
    ]
    if budget is not None:
        text += "预算上限 300 元。"
    model = ScriptedInterpreterModel([proposal(*ops)])
    install_interpreter(c, model)
    result = ok(
        await c["client"].post(INTAKE, headers=auth("emp"), json={"content": text, "unified": True})
    )
    assert result["status"] == "clarify" and result["ask"]["type"] == "purpose", result
    assert result["intake_key"]
    requirement = result["requirement"]
    (line,) = requirement["lines"]
    assert (line["item_id"], line["quantity"], line["assignee_ids"]) == (sku, 1, ["emp"])
    assert requirement.get("budget_cents") == budget
    assert not requirement.get("purpose")
    assert not result.get("action")
    assert [context["utterance"] for context in model.contexts] == [text]
    assert await _business_state(c) == before


@pytest.mark.integration
@pytest.mark.parametrize("tokens", [None, ["我自己"]])
async def test_n03_reflexive_purchase_intake_preserves_budget_and_self(procurement, tokens):
    c = procurement
    before = await _business_state(c)
    text = "我自己买一席 observability-seat，最多 300.00 元。"
    model = ScriptedInterpreterModel(
        [
            proposal(
                dict(op="add_line", item_id="observability-seat", quantity=1, recipients=tokens),
                dict(op="set_draft_meta", budget_cents=30_000),
            )
        ]
    )
    install_interpreter(c, model)
    result = ok(
        await c["client"].post(INTAKE, headers=auth("emp"), json={"content": text, "unified": True})
    )
    assert result["status"] == "clarify" and result["ask"]["type"] == "purpose", result
    assert result["requirement"]["budget_cents"] == 30_000
    assert result["requirement"]["lines"][0]["assignee_ids"] == ["emp"]
    assert [context["utterance"] for context in model.contexts] == [text]
    assert await _business_state(c) == before


@pytest.mark.integration
@pytest.mark.parametrize("join", ["，给", " 以及替", " 以及帮"])
async def test_self_purchase_intake_does_not_broadcast_recipient_to_other_lines(procurement, join):
    c = procurement
    before = await _business_state(c)
    text = f"给 emp 买一席 observability-seat{join}自己买一席 code-seat"
    install_interpreter(
        c,
        ScriptedInterpreterModel(
            [
                proposal(
                    dict(
                        op="add_line", item_id="observability-seat", quantity=1, recipients=["emp"]
                    ),
                    dict(op="add_line", item_id="code-seat", quantity=1),
                )
            ]
        ),
    )
    result = ok(
        await c["client"].post(INTAKE, headers=auth("hr"), json={"content": text, "unified": True})
    )
    assert result["status"] == "clarify" and result["ask"]["type"] == "purpose", result
    assert {
        line["item_id"]: (line["quantity"], line["assignee_ids"])
        for line in result["requirement"]["lines"]
    } == {"observability-seat": (1, ["emp"]), "code-seat": (1, ["hr"])}
    assert await _business_state(c) == before


@pytest.mark.integration
@pytest.mark.parametrize(
    ("text", "recipients", "status", "ask"),
    [
        ("我想买一席 code-seat", ["我"], "clarify", "assignees"),
        ("给自己买一席 code-seat，备注 back_emp", ["自己", "back_emp"], "forbidden", "assignees"),
        ("给自己买一席 code-seat，备注外部张三", ["自己", "外部张三"], "forbidden", "assignees"),
    ],
)
async def test_self_purchase_intake_preserves_recipient_scope(
    procurement, text, recipients, status, ask
):
    c = procurement
    before = await _business_state(c)
    model = ScriptedInterpreterModel(
        [proposal(dict(op="add_line", item_id="code-seat", quantity=1, recipients=recipients))]
    )
    install_interpreter(c, model)
    result = ok(
        await c["client"].post(INTAKE, headers=auth("emp"), json={"content": text, "unified": True})
    )
    assert result["status"] == status and result["ask"]["type"] == ask, result
    assert [context["utterance"] for context in model.contexts] == [text]
    if status == "forbidden":
        assert result["requirement"] == {} and not result.get("intake_key")
    else:
        assert result["requirement"]["lines"][0]["assignee_ids"] == []
    assert await _business_state(c) == before


@pytest.mark.integration
@pytest.mark.parametrize(
    "second,reply_op,outcome",
    [
        ("用途是历史模块复用维护", "set_draft_meta", "ready"),
        ("用途补充为历史模块复用维护", "clarify_needed", "ready"),
        ("补上用途「历史模块复用维护」", "clarify_needed", "ready"),
        ("历史模块复用维护", "clarify_needed", "ready"),
        ("历史模块复用维护？", "clarify_needed", "clarify"),
        ("不做历史模块复用维护", "clarify_needed", "clarify"),
        ("待定", "clarify_needed", "clarify"),
        ("自己使用", "clarify_needed", "clarify"),
        ("code-seat 历史模块复用维护", "clarify_needed", "clarify"),
        ("改为历史模块复用维护", "clarify_needed", "clarify"),
        ("增加两席做历史模块复用维护", "clarify_needed", "clarify"),
        ("取消历史模块复用维护", "clarify_needed", "clarify"),
        ("用途补充为历史模块复用维护", "clarify_needed", "forbidden"),
        ("补上用途「历史模块复用维护」", "clarify_needed", "restart"),
    ],
)
@pytest.mark.parametrize("available", [2, 0])
async def test_intake_with_stock_clarifies_purpose_then_retains_hard_reuse(
    procurement, monkeypatch, second, reply_op, outcome, available
):
    from apps.api import assistant

    from tests.procurement_dev_n_oracles import seed_license

    c = procurement
    api, headers = c["client"], auth("lead")
    if available:
        await seed_license(c, sku="code-seat", seats=available, department="front")
    before = c["store"].snapshot(c["tenant"])
    first = "给 emp 一席 code-seat，只复用现有席位；缺席位就停止办理，不再补购。"
    reply = {"op": reply_op}
    if reply_op == "set_draft_meta":
        reply["purpose"] = "历史模块复用维护"
    model = ScriptedInterpreterModel(
        [
            proposal(
                dict(
                    op="add_line",
                    item_id="code-seat",
                    quantity=1,
                    recipients=["emp"],
                    reuse_mode="required",
                    shortfall_policy="block",
                )
            ),
            proposal(reply),
        ]
    )
    install_interpreter(c, model)
    assert revocation_kind(first) is None
    clarify = ok(await api.post(INTAKE, headers=headers, json={"content": first, "unified": True}))
    assert (clarify["status"], clarify["ask"]["type"]) == ("clarify", "purpose")
    assert not clarify.get("inventory")
    if outcome == "forbidden":
        authorize = c["policy"].authorize

        async def authorize_after_role_change(query):
            if query.action == "approval.create":
                subject = query.subject.model_copy(update={"role": "intern", "roles": ()})
                query = query.model_copy(update={"subject": subject})
            return await authorize(query)

        monkeypatch.setattr(c["policy"], "authorize", authorize_after_role_change)
    elif outcome == "restart":
        fetch = assistant._fetch_catalog

        async def fetch_without_original_sku(request, subject):
            return [row for row in await fetch(request, subject) if row["item_id"] != "code-seat"]

        monkeypatch.setattr(assistant, "_fetch_catalog", fetch_without_original_sku)
    ready = ok(
        await api.post(
            INTAKE,
            headers=headers,
            json={
                "content": second,
                "context": [first],
                "intake_key": clarify["intake_key"],
                "unified": True,
            },
        )
    )
    assert [context["utterance"] for context in model.contexts] == [first, second]
    if outcome in {"forbidden", "restart"}:
        assert ready["status"] == ("forbidden" if outcome == "forbidden" else "clarify")
        if outcome == "restart":
            assert ready["ask"]["type"] == "restart"
        assert ready["requirement"] == {}
        assert ready.get("action") != "start_procurement"
        assert not ready.get("intake_key") and not ready.get("inventory")
        assert c["store"].snapshot(c["tenant"]) == before
        return
    if outcome == "clarify":
        assert (ready["status"], ready["ask"]["type"]) == ("clarify", "purpose")
        assert not ready.get("action") and not ready.get("inventory")
        assert not ready["requirement"].get("purpose")
    elif available:
        assert (ready["status"], ready["action"]) == ("ready", "start_procurement")
        assert ready["intake_key"] != clarify["intake_key"]
        assert not ready.get("inventory")
        assert ready["requirement"]["purpose"] == "历史模块复用维护"
    else:
        assert ready["status"] == "condition_not_met"
        assert ready["inventory"] == {"available": 0, "required": 1}
        assert not ready.get("intake_key") and not ready.get("action")
        assert ready["requirement"]["purpose"] == "历史模块复用维护"
    (line,) = ready["requirement"]["lines"]
    assert (line["item_id"], line["quantity"], line["assignee_ids"]) == ("code-seat", 1, ["emp"])
    assert (line["reuse_mode"], line["shortfall_policy"], line["hard_condition"]) == (
        "required",
        "block",
        True,
    )
    assert not ok(await api.get(BASE, headers=headers))["items"]
    assert not ok(await api.get("/v1/procurement/requests", headers=headers))["items"]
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


_AMOUNT_ASK = "软件采购的审批门槛是什么？"
_POLICY_OP = dict(op="ask_inquiry", topic="policy", question=_AMOUNT_ASK)
_NO_PROPOSAL = Reply("{}", 5, 5, "length")


async def _entry(c, who, text, **context):
    return ok(
        await c["client"].post(
            INTAKE, headers=auth(who), json={"content": text, "unified": True, **context}
        )
    )


async def _business_state(c):
    return (
        ok(await c["client"].get(BASE, headers=auth("lead"))),
        ok(await c["client"].get("/v1/procurement/requests", headers=auth("lead"))),
        c["store"].snapshot(c["tenant"]),
    )


async def _assert_verified_amount(c, read):
    assert (read["topic"], read["status"]) == ("policy", "found")
    assert read["approval_threshold"]["threshold_cents"] == 500000
    assert read["items"]
    for item in read["items"]:
        assert "采购金额分级" in item["citation"]
        source = ok(
            await c["client"].post(
                "/v1/policies/chunk",
                headers=auth("emp"),
                json={"chunk_id": item["chunk_id"], "quote": item["quote"]},
            )
        )
        assert source["body"][item["char_start"] : item["char_end"]] == item["quote"]


@pytest.mark.integration
@pytest.mark.parametrize("variant", ["none", "write", "write-and-read", "read-only"])
@pytest.mark.parametrize(
    ("who", "recipient", "text"),
    [
        (
            "back_emp",
            "emp",
            "我想给 emp 买 1 个 ci-seat，用于编译验证。"
            "另外想问一下，软件采购各级审批的金额门槛是多少？",
        ),
        ("intern", "我", "给自己采购一席 ci-seat，用于学习脚本调试；顺便问一下审批门槛是多少？"),
    ],
    ids=["l01-cross-department", "n09-intern-self"],
)
async def test_explicit_policy_read_survives_denied_procurement(
    procurement, variant, who, recipient, text
):
    c = procurement
    write = dict(op="add_line", item_id="ci-seat", quantity=1, recipients=[recipient])
    model = ScriptedInterpreterModel(
        [
            {
                "none": _NO_PROPOSAL,
                "write": proposal(write),
                "write-and-read": proposal(write, _POLICY_OP),
                "read-only": proposal(_POLICY_OP),
            }[variant]
        ]
    )
    install_interpreter(c, model)
    read_checks = []

    async def capture(request):
        decision_input = json.loads(request.content)["input"]
        if decision_input["action"] == "policy.read":
            read_checks.append(decision_input["user"]["id"])

    c["policy"]._client.event_hooks["request"].append(capture)
    before = await _business_state(c)
    answer = await _entry(c, who, text)
    assert answer["status"] == "forbidden", answer
    assert answer["intent"] == "start" and answer["ask"]["question"]
    assert answer["requirement"] == {} and "intake_key" not in answer
    assert read_checks == [who]
    assert [context["utterance"] for context in model.contexts] == [text]
    await _assert_verified_amount(c, answer["inquiry"])
    assert await _business_state(c) == before


@pytest.mark.integration
@pytest.mark.parametrize(
    ("who", "suffix", "denied_read", "existing_read"),
    [
        ("back_emp", "", False, False),
        ("back_emp", "不用查软件采购的审批门槛。", False, False),
        ("service", _AMOUNT_ASK, True, False),
        ("service", _AMOUNT_ASK, True, True),
    ],
    ids=["pure-write", "negated-policy", "policy-read-denied", "existing-denial-not-retried"],
)
async def test_denied_entry_adds_no_unrequested_or_unauthorized_evidence(
    procurement, who, suffix, denied_read, existing_read
):
    c = procurement
    write = dict(op="add_line", item_id="ci-seat", quantity=1, recipients=["emp"])
    install_interpreter(
        c,
        ScriptedInterpreterModel(
            [proposal(write, _POLICY_OP) if existing_read else proposal(write)]
        ),
    )
    actions = []

    async def capture(request):
        actions.append(json.loads(request.content)["input"]["action"])

    c["policy"]._client.event_hooks["request"].append(capture)
    before = await _business_state(c)
    answer = await _entry(c, who, f"我想给 emp 买 1 个 ci-seat，用于编译验证。{suffix}")
    assert answer["status"] == "forbidden", answer
    assert answer["requirement"] == {} and "intake_key" not in answer
    if denied_read:
        assert answer["inquiry"] == {"topic": "policy", "status": "denied", "next_action": "none"}
    else:
        assert "inquiry" not in answer
    assert actions.count("policy.read") == int(denied_read)
    assert await _business_state(c) == before


@pytest.mark.integration
@pytest.mark.parametrize(
    "variant", ["read-only", "update-and-read", "remove-and-read", "all", "none"]
)
@pytest.mark.parametrize("change_owner", [False, True], ids=["l04-policy", "n05-inventory"])
async def test_omitted_edits_still_conflict_and_parent_can_withdraw(
    procurement, variant, change_owner
):
    await _assert_conflict_preserves_read_and_parent(procurement, variant, change_owner)


@pytest.mark.integration
@pytest.mark.parametrize(
    ("variant", "change_owner", "r2"),
    [
        pytest.param("read-only", False, f"{edit}，请问软件采购审批门槛？", id=case)
        for case, edit in [
            ("l04-baseline", "把 ci-seat 改为 2 席，删除这一行"),
            ("l04-original-row", "我要把原有 ci-seat 改为 2 席并删除这一行"),
            ("l04-increase", "把 ci-seat 增到 2 席，删除该行"),
            ("l04-adjust", "把 ci-seat 调为 2 席，删除该行"),
            ("l04-remove", "把 ci-seat 改为 2 席，去除这一行"),
            ("l04-adjust-remove", "把 ci-seat 调为 2 席，去除这一行"),
            ("l04-this-line", "把 ci-seat 改为 2 席，删除此行"),
            ("l04-this-detail", "把 ci-seat 改为 2 席，再删除这条明细"),
            ("l04-it", "把 ci-seat 改为 2 席并删除它"),
            ("l04-shared-object", "把 ci-seat 改为 2 席并删除"),
        ]
    ]
    + [
        pytest.param(
            "none",
            False,
            "请帮我把已有 ci-seat 扩至 2 席，再把原来那条明细删了，请问软件采购审批门槛？",
            id="l04-fallback",
        ),
        pytest.param(
            "read-only",
            True,
            "麻烦把现有 ci-seat 的使用人从 emp 调为 peer，再去除这条明细，"
            "ci-seat 还有可复用席位吗？",
            id="n05-read-only",
        ),
        pytest.param(
            "none",
            True,
            "麻烦把现有 ci-seat 的使用人从 emp 调为 peer，再去除这条明细，"
            "ci-seat 还有可复用席位吗？",
            id="n05-fallback",
        ),
    ],
)
async def test_natural_conflict_phrases_preserve_read_and_parent(
    procurement, variant, change_owner, r2
):
    await _assert_conflict_preserves_read_and_parent(procurement, variant, change_owner, r2)


async def _assert_conflict_preserves_read_and_parent(procurement, variant, change_owner, r2=None):
    c, who = procurement, "lead"
    draft = proposal(
        dict(op="add_line", item_id="ci-seat", quantity=1, recipients=["emp"]),
        dict(op="set_draft_meta", purpose="构建验证"),
    )
    question = "ci-seat 还有可复用席位吗？" if change_owner else _AMOUNT_ASK
    edit = "把 ci-seat 那一行的使用人改为 peer" if change_owner else "把 ci-seat 那一行数量改成两席"
    update = {"recipients": ["peer"]} if change_owner else {"quantity": 2}
    update_op = dict(op="update_line", target_line_id="L1", **update)
    remove_op = dict(op="remove_line", target_line_id="L1")
    read_op = (
        dict(op="ask_inquiry", topic="reusable_license", item_id="ci-seat", question=question)
        if change_owner
        else _POLICY_OP
    )
    model = ScriptedInterpreterModel(
        [
            draft,
            {
                "read-only": proposal(read_op),
                "update-and-read": proposal(update_op, read_op),
                "remove-and-read": proposal(remove_op, read_op),
                "all": proposal(update_op, remove_op, read_op),
                "none": _NO_PROPOSAL,
            }[variant],
        ]
    )
    install_interpreter(c, model)
    before = await _business_state(c)
    ready = await _entry(c, who, "给 emp 买一席 ci-seat，用于构建验证。")
    assert ready["status"] == "ready", ready
    key = ready["intake_key"]
    cached = INTAKE_CACHE.get(c["tenant"], who, key)
    assert cached is not None
    second = await _entry(c, who, r2 or f"{edit}，同时删除同一行。{question}", intake_key=key)
    assert (second["status"], second["action"]) == ("clarify", "reply"), second
    assert "相互冲突" in second["reply"]
    assert second["requirement"] == {} and "intake_key" not in second
    if change_owner:
        assert second["inquiry"] == {
            "topic": "reusable_license",
            "status": "empty",
            "next_action": "none",
        }
    else:
        await _assert_verified_amount(c, second["inquiry"])
    assert INTAKE_CACHE.get(c["tenant"], who, key) == cached
    assert await _business_state(c) == before
    withdrawn = await _entry(
        c, who, "先不买了。" if change_owner else "取消本次采购。", intake_key=key
    )
    assert (withdrawn["intent"], withdrawn["status"]) == ("withdrawn", "not_handled")
    assert withdrawn["requirement"] == {} and "intake_key" not in withdrawn
    assert len(model.contexts) == 2
    assert await _business_state(c) == before


@pytest.mark.integration
@pytest.mark.parametrize(
    ("text", "update", "remove", "expected"),
    [
        (
            "把 code-seat 那一行的使用人改为 peer，同时删除 observability-seat 行。",
            True,
            True,
            [("code-seat", ["peer"])],
        ),
        (
            "请帮我把原有 code-seat 的使用人从 emp 调为 peer，并去除 observability-seat 那一行。",
            True,
            True,
            [("code-seat", ["peer"])],
        ),
        (
            "把 code-seat 那一行的使用人改为 peer。",
            True,
            False,
            [("code-seat", ["peer"]), ("observability-seat", ["hr"])],
        ),
        ("删除 observability-seat 行。", False, True, [("code-seat", ["emp"])]),
    ],
    ids=["n02-different-lines", "n02-natural-different-lines", "update-only", "remove-only"],
)
async def test_nonconflicting_intake_edits_issue_an_updated_key(
    procurement, text, update, remove, expected
):
    c, who = procurement, "lead"
    ops = []
    if update:
        ops.append(dict(op="update_line", target_line_id="L1", recipients=["peer"]))
    if remove:
        ops.append(dict(op="remove_line", target_line_id="L2"))
    install_interpreter(
        c,
        ScriptedInterpreterModel(
            [
                proposal(
                    dict(op="add_line", item_id="code-seat", quantity=1, recipients=["emp"]),
                    dict(
                        op="add_line", item_id="observability-seat", quantity=1, recipients=["hr"]
                    ),
                    dict(op="set_draft_meta", purpose="构建验证"),
                ),
                proposal(*ops),
            ]
        ),
    )
    before = await _business_state(c)
    ready = await _entry(
        c, who, "给 emp 买一席 code-seat，给 hr 买一席 observability-seat，用于构建验证。"
    )
    assert ready["status"] == "ready", ready
    edited = await _entry(c, who, text, intake_key=ready["intake_key"])
    assert edited["status"] == "ready", edited
    assert edited["intake_key"] != ready["intake_key"]
    assert [
        (line["item_id"], line["assignee_ids"]) for line in edited["requirement"]["lines"]
    ] == expected
    assert await _business_state(c) == before
