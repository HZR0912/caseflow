"""Versioned assistant line edits and literal stock-gated drafting over HTTP."""

import asyncio
import json
from uuid import uuid4

import pytest
import respx
from apps.api.assistant import routing_router
from core.assistant.procurement_goal import PREDICATES
from core.assistant.procurement_interpreter import AddLineOp, TurnProposal
from core.assistant.procurement_ops import ground_line_adds
from core.assistant.service import Conversations

from tests.test_batch1_procurement_rules_integration import conversation, turn
from tests.test_d2_assistant_integration import BASE, new, ok, post
from tests.test_d4_procurement_integration import commit, proposal
from tests.test_d5_onboarding_integration import setup as setup_onboarding
from tests.test_investigation_integration import (
    investigation_api,
    live,
    replay,
    send_turn,
    turn_body,
)
from tests.test_investigation_subgraph import MODEL_URL, call, completion
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_procurement_integration import procurement, quote

__all__ = ["closed", "investigation_api", "live", "opa_server", "procurement"]
pytestmark = pytest.mark.integration

Q3 = (
    "请先查看持续集成席位（ci-seat）有多少可复用库存，只有足够3席才起草采购，"
    "预算不超过200元，用于夜间构建。"
)
NO_BUDGET = "先查持续集成席位（ci-seat）的可复用库存，够三席再起草采购，用于夜间构建。"
WHO = "peer"


def edit(version, *edits, **fields):
    return {
        "turn_key": str(uuid4()),
        "expected_version": version,
        "content": "更正采购草稿",
        "procurement_line_edit": {"edits": list(edits), **fields},
    }


def update(line, **fields):
    return {"op": "update", "line_id": line, **fields}


def remove(line):
    return {"op": "remove", "line_id": line}


def add(item_id, quantity=1, assignee_ids=(), **fields):
    return {
        "op": "add",
        "item_id": item_id,
        "quantity": quantity,
        "assignee_ids": list(assignee_ids),
        **fields,
    }


async def change(c, sid, command):
    return await post(c, f"/{sid}/turns", command, WHO)


async def view(c, sid, suffix=""):
    return await c["client"].get(f"{BASE}/{sid}{suffix}", headers=auth(WHO))


async def test_line_edit_is_atomic_replayable_and_versioned(procurement):
    c = procurement
    sid = await conversation(c, WHO)
    text = "请准备一份采购草稿：一席代码托管和一席持续集成，用于维护项目代码和自动构建。"
    ini = ok(await turn(c, sid, 0, text, WHO))
    first, second = ini["requirement_state"]["lines"]
    assert (first["item_id"], second["item_id"]) == ("code-seat", "ci-seat")
    a, b = first["line_id"], second["line_id"]
    version = ini["version"]
    duplicate = await change(c, sid, edit(version, update(b, item_id=first["item_id"])))
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"] == "assistant_procurement_line_duplicate"
    assert duplicate.json()["current_version"] == version
    forbidden = await change(c, sid, edit(version, update(b, assignee_ids=["outside-scope"])))
    assert forbidden.status_code == 403
    forged = await change(c, sid, edit(version, update(b, topup_limit=7)))
    assert forged.status_code == 422
    reqs = [edit(version, update(b, quantity=n), purpose="夜间构建") for n in (2, 3)]
    results = await asyncio.gather(*(change(c, sid, body) for body in reqs))
    winner = next(i for i, response in enumerate(results) if response.status_code == 200)
    assert results[1 - winner].status_code == 409
    assert results[1 - winner].json()["detail"] in {
        "assistant_version_conflict",
        "assistant_version_conflict_reload_required",
    }
    saved = ok(results[winner])
    state = saved["requirement_state"]
    assert state["lines"][0] == first
    assert state["lines"][1]["quantity"] == winner + 2
    assert state["purpose"] == "夜间构建"
    assert ok(await change(c, sid, reqs[winner]))["replayed"]
    assert (await change(c, sid, {**reqs[winner], "content": "不一样"})).json()[
        "detail"
    ] == "assistant_turn_key_payload_mismatch"
    assert ok(await view(c, sid))["requirement_state"] == state
    deleted = ok(await change(c, sid, edit(saved["version"], remove(b))))
    assert [line["line_id"] for line in deleted["requirement_state"]["lines"]] == [a]
    stale_id = await change(c, sid, edit(deleted["version"], update(b, quantity=4)))
    assert stale_id.json()["detail"] == "assistant_procurement_draft_requirement_changed"
    last = await change(c, sid, edit(deleted["version"], remove(a)))
    assert last.json()["detail"] == "assistant_procurement_last_line_reset_required"
    assert ok(await view(c, sid))["version"] == deleted["version"]


async def seeded_draft(c, lines, **fields):
    """Exercise the HTTP command against an existing server-written draft shape."""
    sid = await conversation(c, WHO)
    initial = ok(await turn(c, sid, 0, "办一席 ci-seat，用于构建", WHO))
    conv = Conversations(c["service"])
    subject = c["subjects"][WHO]
    async with c["service"].connection() as conn:
        row = await (
            await conn.execute(
                "SELECT content FROM assistant_turns WHERE session_id=%s AND version=%s",
                (sid, initial["version"]),
            )
        ).fetchone()
        saved = conv.open(subject, sid, row["content"])
        saved["requirement_state"] = {
            "intent": "start",
            "purpose": "夜间构建",
            "lines": lines,
            "next_line_seq": len(lines) + 1,
            **fields,
        }
        await conn.execute(
            "UPDATE assistant_turns SET content=%s WHERE session_id=%s AND version=%s",
            (conv.seal(subject, sid, saved), sid, initial["version"]),
        )
    return sid, initial["version"]


def draft_line(number, item=None, quantity=1):
    return {"line_id": f"L{number}", "item_id": item, "quantity": quantity, "assignee_ids": []}


async def test_add_replays_and_can_mix_with_updates_and_removals(procurement):
    c = procurement
    old = [draft_line(1, "ci-seat"), draft_line(2, "code-seat")]
    sid, version = await seeded_draft(
        c, old, next_line_seq=7, draft={"lines": old, "purpose": "夜间构建"}
    )
    before = c["store"].snapshot(c["tenant"])
    command = edit(version, add("design-seat", 2, [WHO], reuse=True))
    appended = ok(await change(c, sid, command))
    state = appended["requirement_state"]
    assert state["lines"][:2] == old and "draft" not in state
    added = state["lines"][2]
    assert (added["line_id"], added["item_id"], added["quantity"]) == ("L7", "design-seat", 2)
    assert added["assignee_ids"] == [WHO] and added["reuse"] == "preferred"
    assert not added["hard_condition"] and added["topup_limit"] is None
    assert state["next_line_seq"] == 8 and state["ask"]["type"] == "assignees"
    replayed = ok(await change(c, sid, command))
    assert replayed["replayed"] and replayed["requirement_state"] == state
    mixed = ok(
        await change(
            c,
            sid,
            edit(
                appended["version"],
                add("sandbox-seat", assignee_ids=[WHO]),
                update("L1", quantity=2),
                remove("L7"),
                add("observability-seat", assignee_ids=[WHO]),
            ),
        )
    )
    state = mixed["requirement_state"]
    assert [(row["line_id"], row["item_id"], row["quantity"]) for row in state["lines"]] == [
        ("L1", "ci-seat", 2),
        ("L2", "code-seat", 1),
        ("L8", "sandbox-seat", 1),
        ("L9", "observability-seat", 1),
    ]
    assert not state["lines"][-1]["reuse"] and state["next_line_seq"] == 10
    assert ok(await view(c, sid))["requirement_state"] == state
    assert c["store"].snapshot(c["tenant"]) == before


async def test_add_rejects_ineligible_input_atomically(procurement):
    c = procurement
    sid, version = await seeded_draft(c, [draft_line(1, "ci-seat"), draft_line(2, "code-seat")])
    before = ok(await view(c, sid))
    for operations, status, detail in [
        ((add("ci-seat"),), 409, "assistant_procurement_line_duplicate"),
        ((add("design-seat"), add("design-seat")), 409, "assistant_procurement_line_duplicate"),
        (
            (add("design-seat"), update("L1", item_id="design-seat")),
            409,
            "assistant_procurement_line_duplicate",
        ),
        ((add("ci-seat"), remove("L1")), 409, "assistant_procurement_line_duplicate"),
        ((add("not-in-catalog"),), 409, "assistant_procurement_draft_invalid"),
        (
            (add("design-seat", assignee_ids=["back_emp"]),),
            403,
            "assistant_procurement_recipient_scope_blocked",
        ),
        ((add("design-seat", 1, [WHO, WHO]),), 422, "assistant_procurement_draft_invalid"),
        ((add("design-seat", 2, [WHO, WHO]),), 422, "assistant_procurement_draft_invalid"),
        (
            (remove("L1"), remove("L2"), add("design-seat")),
            409,
            "assistant_procurement_last_line_reset_required",
        ),
    ]:
        denied = await change(c, sid, edit(version, *operations))
        assert denied.status_code == status, denied.text
        assert denied.json()["detail"] == detail
    for invalid in (
        add("design-seat", reuse="required"),
        add("design-seat", topup_limit=2),
        add("design-seat", hard_condition=True),
        add("design-seat", quantity=True),
    ):
        assert (await change(c, sid, edit(version, invalid))).status_code == 422
    after = ok(await view(c, sid))
    assert after["version"] == version and after["requirement_state"] == before["requirement_state"]


async def test_add_caps_final_line_count_and_rechecks_amount_condition(procurement):
    c = procurement
    condition = {"kind": "below_approval_threshold", "threshold_cents": 500000, "policy_version": 1}
    sid, version = await seeded_draft(
        c,
        [
            draft_line(1, "ci-seat"),
            draft_line(2, "code-seat"),
            draft_line(3, "design-seat"),
            draft_line(4, "sandbox-seat"),
            draft_line(5),
        ],
        investigation_preconditions=[condition],
    )
    denied = await change(c, sid, edit(version, add("observability-seat")))
    assert (
        denied.status_code == 409
        and denied.json()["detail"] == "assistant_procurement_draft_invalid"
    )
    saved = ok(await change(c, sid, edit(version, add("observability-seat"), remove("L5"))))
    state = saved["requirement_state"]
    assert len(state["lines"]) == 5 and state["lines"][-1]["line_id"] == "L6"
    assert state[PREDICATES] == [{"kind": "below_approval_threshold"}]
    assert state["ask"]["type"] == "condition" and not state.get("investigation_preconditions")


async def test_add_is_rejected_on_an_onboarding_batch_demand(procurement):
    c = procurement
    await setup_onboarding(c)
    sid = await new(c, "onboarding", "hr")
    batch = ok(
        await post(
            c,
            f"/{sid}/onboarding-batch",
            {
                "expected_version": 0,
                "person_ids": ["emp", "peer"],
                "item_ids": ["design-seat"],
            },
            "hr",
        )
    )
    demand = batch["demand"]["session_id"]
    saved = ok(await turn(c, demand, 0, "办一席 ci-seat，用于构建", "hr"))
    assert saved["requirement_state"].get("item_id") == "ci-seat"
    denied = await post(c, f"/{demand}/turns", edit(saved["version"], add("code-seat")), "hr")
    assert (
        denied.status_code == 409
        and denied.json()["detail"] == "assistant_procurement_line_edit_unavailable"
    )


@pytest.mark.parametrize("complete", [True, False])
async def test_pending_item_ask_allows_completing_or_removing_the_row(procurement, complete):
    c = procurement
    fixed, pending = draft_line(1, "ci-seat"), draft_line(2, quantity=2)
    sid, version = await seeded_draft(
        c, [fixed, pending], pending_line=pending, ask={"type": "item"}
    )
    options = ok(await view(c, sid, "/procurement-options"))
    assert options["line_edit_allowed"] and options["requirement_state"]["ask"]["type"] == "item"
    operation = update("L2", item_id="code-seat") if complete else remove("L2")
    saved = ok(await change(c, sid, edit(version, operation)))["requirement_state"]
    assert saved["lines"][0] == fixed
    assert saved.get("pending_line") is None and (saved.get("ask") or {}).get("type") != "item"
    assert [(line["line_id"], line["item_id"], line["quantity"]) for line in saved["lines"]] == (
        [("L1", "ci-seat", 1), ("L2", "code-seat", 2)] if complete else [("L1", "ci-seat", 1)]
    )


async def test_repairs_duplicate_rows_in_steps_without_losing_the_stock_condition(procurement):
    c = procurement
    condition = {"kind": "min_available", "item_id": "ci-seat", "required": 3}
    sid, version = await seeded_draft(
        c,
        [draft_line(i, "ci-seat") for i in (1, 2, 3)],
        investigation_preconditions=[{**condition, "department_id": "front"}],
        ask={"type": "line"},
    )
    first = ok(await change(c, sid, edit(version, remove("L1"))))
    state = first["requirement_state"]
    assert [line["line_id"] for line in state["lines"]] == ["L2", "L3"]
    assert state[PREDICATES] == [condition] and state["ask"]["type"] == "condition"
    second = ok(await change(c, sid, edit(first["version"], remove("L3"))))
    state = second["requirement_state"]
    assert state["lines"] == [draft_line(2, "ci-seat")]
    assert state[PREDICATES] == [condition] and state["ask"]["type"] == "condition"
    options = ok(await view(c, sid, "/procurement-options"))
    assert options["line_edit_allowed"]
    assert (
        options["stock_plan"]["error_code"] == "assistant_observation_changed_new_proposal_required"
    )
    refused = await post(
        c, f"/{sid}/procurement-prepare", {"expected_version": second["version"]}, WHO
    )
    assert refused.status_code == 409
    assert refused.json()["detail"] == "assistant_observation_changed_new_proposal_required"


async def test_edit_keeps_outstanding_recheck_and_recomputes_pending_items(procurement):
    c = procurement
    sid, version = await seeded_draft(
        c,
        [draft_line(1, "ci-seat"), draft_line(2, "code-seat")],
        investigation_required=True,
        investigation_pending_items=["ci-seat"],
        ask={"type": "condition"},
    )
    for operations, fields, pending in [
        ((), {"purpose": "新版构建"}, ["ci-seat"]),
        ((update("L1", assignee_ids=[WHO]),), {}, ["ci-seat"]),
        ((update("L1", quantity=2),), {}, ["ci-seat"]),
        ((remove("L1"),), {}, ["code-seat"]),
    ]:
        saved = ok(await change(c, sid, edit(version, *operations, **fields)))
        state = saved["requirement_state"]
        assert state["investigation_required"] and state["ask"]["type"] == "condition"
        assert state["investigation_pending_items"] == pending
        version = saved["version"]


@pytest.mark.parametrize("draft_status", ["submitted", "withdrawn", "restored"])
async def test_line_edit_unavailable_on_ineligible_drafts(procurement, draft_status):
    c = procurement
    if draft_status == "submitted":
        issued = ok(await quote(c, "ci-seat", 1, WHO))
        sid, preview = await proposal(
            c,
            [
                {
                    "item_id": "ci-seat",
                    "quantity": 1,
                    "assignee_ids": [WHO],
                    "quote": issued["quote"],
                }
            ],
            5500,
            WHO,
        )
        await commit(c, sid, preview, WHO)
    else:
        sid = await conversation(c, WHO)
        original = ok(await turn(c, sid, 0, "办一席 ci-seat，用于构建", WHO))
        if draft_status == "withdrawn":
            cancelled = ok(await turn(c, sid, original["version"], "先别办了", WHO))
            assert cancelled["requirement_state"]["intent"] == "withdrawn"
        else:
            ok(
                await post(
                    c,
                    f"/{sid}/procurement-draft/restore",
                    {
                        "expected_version": original["version"],
                        "target": {"turn_key": original["turn_key"]},
                    },
                    WHO,
                )
            )
    snapshot = ok(await view(c, sid))
    assert not snapshot["line_edit_allowed"]
    for operation in (update("L1", quantity=2), add("code-seat")):
        response = await change(c, sid, edit(snapshot["version"], operation))
        assert response.status_code == 409
        assert response.json()["detail"] == "assistant_procurement_line_edit_unavailable"
    assert ok(await view(c, sid))["version"] == snapshot["version"]


async def test_pending_selection_does_not_append_or_guess_unknown_sku():
    base = {
        "lines": [{"line_id": "L2", "quantity": 2}],
        "ask": {"type": "item"},
        "next_line_seq": 3,
    }
    catalog = [{"item_id": "ci-seat", "name": "持续集成席位"}]

    def proposal(sku):
        return TurnProposal(schema_version=2, ops=[AddLineOp(op="add_line", item_id=sku)])

    [known] = ground_line_adds(
        proposal("ci-seat"), "我是想买 ci-seat，不是再加一行", base, catalog
    ).ops
    assert (known.op, known.target_line_id, known.new_item_id) == ("update_line", "L2", "ci-seat")
    [unknown] = ground_line_adds(proposal("unknown-seat"), "未知超算软件", base, catalog).ops
    assert unknown.op == "clarify_needed"
    [guessed] = ground_line_adds(proposal("ci-seat"), "未知超算软件", base, catalog).ops
    assert guessed.op == "clarify_needed"
    [explicit] = ground_line_adds(proposal(None), "再添两席，款式之后定", base, catalog).ops
    assert explicit.op == "add_line"


def stock_model(router):
    calls = [
        call("read_catalog", '{"query":"ci-seat"}', "catalog"),
        call("read_reusable_licenses", '{"item_id":"ci-seat"}', "stock"),
    ]
    ops = [
        {"op": "add_line", "item_id": "ci-seat", "quantity": 3, "reuse_mode": "required"},
        {"op": "set_draft_meta", "purpose": "夜间构建"},
    ]

    def reply(request):
        envelope = json.loads(request.content)
        if "tools" not in envelope:
            return completion(proposal={"schema_version": 2, "ops": ops})
        if any(msg["role"] == "tool" for msg in envelope["messages"]):
            return completion()
        return completion(calls=calls)

    return router.post(MODEL_URL).mock(side_effect=reply)


@pytest.mark.parametrize("text", [Q3, NO_BUDGET])
@pytest.mark.parametrize("quantity", [2, 3])
async def test_q3_real_graph_has_only_a_stock_predicate(investigation_api, text, quantity):
    c = investigation_api
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE mockcorp_state SET state=jsonb_set(state,"
            "'{orders,front-1,quantity}',to_jsonb(%s::int)) WHERE tenant=%s",
            (quantity, c["tenant"]),
        )
    sid = await new(c, "procurement", "lead")
    with respx.mock(assert_all_called=False) as router:
        _, quote = replay(c, router, with_second=True)
        model = stock_model(router)
        saved = ok(await send_turn(c, sid, turn_body(text)))
        state = saved["requirement_state"]
        [trace] = saved["investigation"]["condition_trace"]
        assert trace["condition"] == "min_available" and trace["source_ids"]
        assert trace["outcome"] == ("true" if quantity == 3 else "false")
        current = ok(await c["client"].get(f"{BASE}/{sid}", headers=auth("lead")))
        assert current["turns"][-1]["content"] == text
        assert not current["proposals"] and not current["submissions"] and quote.call_count == 0
        assert model.call_count == 3
        if quantity == 2:
            assert not state.get("lines")
            assert "未" in saved["procurement_reply"]
        else:
            [line] = state["lines"]
            assert (line["item_id"], line["quantity"]) == ("ci-seat", 3)
            assert state.get("budget_cents") == (20000 if text == Q3 else None)
            [condition] = state["investigation_preconditions"]
            assert condition["required"] == 3
            downgrade = await post(
                c,
                f"/{sid}/turns",
                edit(saved["version"], update(line["line_id"], reuse=False)),
                "lead",
            )
            assert downgrade.status_code == 409
            assert downgrade.json()["detail"] == "assistant_procurement_draft_requirement_changed"
            modified = ok(
                await post(
                    c,
                    f"/{sid}/turns",
                    edit(saved["version"], update(line["line_id"], item_id="editor-seat")),
                    "lead",
                )
            )
            after = modified["requirement_state"]
            assert "investigation_preconditions" not in after
            assert after["lines"][0]["reuse"] == "required"
            assert after["ask"]["type"] == "condition"
            blocked = await post(
                c,
                f"/{sid}/procurement-prepare",
                {"expected_version": modified["version"], "quote": False},
                "lead",
            )
            assert blocked.status_code == 409
            assert blocked.json()["detail"] == "assistant_observation_changed_new_proposal_required"
            assert quote.call_count == 0


async def test_intake_cache_is_not_evidence_and_options_report_stock_drift(investigation_api):
    c = investigation_api
    c["app"].include_router(routing_router)
    headers = auth("lead")
    api = c["client"]
    with respx.mock(assert_all_called=False) as router:
        _, quote = replay(c, router)
        model = stock_model(router)
        body = {"content": Q3, "unified": True}
        entry = ok(await api.post("/v1/assistant/procurement-intake", headers=headers, json=body))
        assert entry["status"] == "ready"
        cached = {**body, "intake_key": entry["intake_key"]}
        started = ok(
            await post(
                c,
                "",
                {"business_type": "procurement", "procurement_intake": cached},
                "lead",
                str(uuid4()),
            )
        )
        existing = await new(c, "procurement", "lead")
        assert ok(await send_turn(c, existing, turn_body(Q3)))["requirement_state"]["lines"]
        options = ok(await api.get(f"{BASE}/{existing}/procurement-options", headers=headers))
        assert options["line_edit_allowed"]
        [assignment] = options["stock_plan"]["assignment_lines"]
        assert assignment["line_id"] == options["requirement_state"]["lines"][0]["line_id"]
        async with c["service"].connection() as conn:
            await conn.execute(
                "UPDATE mockcorp_state SET state=jsonb_set(state,"
                "'{orders,front-1,quantity}', '2') WHERE tenant=%s",
                (c["tenant"],),
            )
        options = ok(await api.get(f"{BASE}/{existing}/procurement-options", headers=headers))
        assert options["version"] == 1 and options["line_edit_allowed"]
        assert options["catalog"] and options["people"] and options["requirement_state"]["lines"]
        assert "licenses" in options
        stock_plan = options["stock_plan"]
        assert stock_plan["status"] == "condition_not_met"
        assert stock_plan["error_code"] == "assistant_procurement_condition_not_met"
        assert "采购条件" in stock_plan["reason"]
        assert stock_plan["lines"] == stock_plan["assignment_lines"] == []
        draft = {**turn_body(Q3), "intake_key": entry["intake_key"]}
        receipt = ok(await send_turn(c, started["id"], draft))
        assert not receipt["requirement_state"].get("lines")
        assert receipt["investigation"]["condition_trace"][0]["outcome"] == "false"
        assert model.call_count == 9 and quote.call_count == 0
        assert ok(await send_turn(c, started["id"], draft))["replayed"]
        assert model.call_count == 9


async def test_quantity_change_clears_legacy_topup_and_reuse_can_be_revoked(procurement):
    c = procurement
    sid = await conversation(c, WHO)
    opening = turn_body("办 3 席 ci-seat，优先复用，只补买 1 席，预算 120 元")
    saved = ok(await change(c, sid, opening))
    read = ok(await view(c, sid))
    prior = read["requirement_state"]
    retried = ok(await change(c, sid, opening))
    assert (
        retried["replayed"] and retried["requirement_state"] == saved["requirement_state"] == prior
    )
    assert "project_line_ids" not in read["turns"][-1]
    source = (prior.get("lines") or [prior])[0]
    assert source["topup_limit"] == 1 and source["reuse"] == "preferred"
    line_id = source["line_id"]
    modified = ok(await change(c, sid, edit(saved["version"], update(line_id, quantity=4))))
    state = modified["requirement_state"]
    [line] = state["lines"]
    assert line["line_id"] == line_id and line["reuse"] == "preferred"
    assert not line.get("topup_limit") and not state.get("topup_limit")
    no_reuse = ok(await change(c, sid, edit(modified["version"], update(line_id, reuse=False))))
    state = no_reuse["requirement_state"]
    assert not state.get("reuse") and not state["lines"][0].get("reuse")
    assert state["budget_cents"] == 12000
