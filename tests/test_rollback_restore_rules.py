"""Rollback restores demand intent, not purchasing authority or old evidence."""

from uuid import uuid4

import pytest
from core.assistant.procurement_conversation import (
    interpreter_scoreboard,
    project_proposal,
    recent_turns_summary,
)
from core.assistant.procurement_interpreter import SetDraftMetaOp
from core.assistant.procurement_ops import reduce_procurement_draft
from core.assistant.restore_rules import rebuild_requirement_state
from core.errors import ApprovalError

from tests.test_batch1_procurement_rules_integration import conversation, prepare, save, turn
from tests.test_d2_assistant_integration import BASE, ok, post
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p7_completion_integration import purchased_unassigned
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]

ROSTER = {
    "department_id": "dev",
    "items": [{"id": "good", "department_id": "dev"}, {"id": "outside", "department_id": "other"}],
}


def restored(target, current=None, *, roster=ROSTER, seq=1):
    return rebuild_requirement_state(
        current=current or {}, target=target, roster=roster, next_line_seq=seq
    )


def test_restore_whitelists_every_alias_and_normalizes_the_older_lines():
    stale = {
        "topup": "fill",
        "topup_limit": 5,
        "shortfall_policy": "topup_fill",
        "exception_reason": "old reason",
        "quote": "old quote",
        "evidence_refs": ["old-ref"],
        "reuse_allocations": [{"order_id": "old"}],
        "allocation_summary": {"old": True},
        "intake_id": "old-intake",
        "inquiry_context": {"old": True},
    }
    target = {
        **stale,
        "budget_cents": 150,
        "deferred_assignment": True,
        "purpose": "build",
        "lines": [
            {
                **stale,
                "item_id": "ci-seat",
                "quantity": 3,
                "assignee_ids": ["good", "outside"],
                "line_id": "L5",
            },
            {
                **stale,
                "item_id": "design-seat",
                "quantity": 1,
                "assignee_ids": ["good"],
                "reuse_mode": "required",
            },
        ],
        "pending_line": {**stale, "quantity": 2, "assignee_ids": ["good"]},
        "draft": {**stale, "lines": [{**stale, "item_id": "ci-seat"}]},
    }
    state = restored(target, {"budget_cents": 0, "next_line_seq": 52}, seq=83)
    assert state["budget_cents"] == 0 and state["deferred_assignment"] is True
    assert state["purpose"] == "build" and state["next_line_seq"] == 85
    assert [line["line_id"] for line in state["lines"]] == ["L5", "L83", "L84"]
    first, second, pending = state["lines"]
    assert first["assignee_ids"] == ["good"] and first["restore_assignees_pending"]
    assert first["reuse"] == "preferred"
    assert second["reuse"] == "required" and second["condition_recheck_required"]
    assert state["condition_recheck_required"] and pending == state["pending_line"]
    assert state["ask"]["type"] == "item"
    assert "draft" not in state and all(
        not stale.keys() & entry.keys() for entry in (state, *state["lines"], state["pending_line"])
    )
    assert target["lines"][0]["assignee_ids"] == ["good", "outside"]


@pytest.mark.parametrize("roster", [None, {}, {"department_id": "dev", "items": None}])
def test_broken_directory_is_not_an_empty_directory(roster):
    with pytest.raises(ApprovalError) as exc:
        restored({}, roster=roster)
    assert exc.value.status == 503


def test_restore_keeps_predicates_but_not_investigation_observations():
    target = {
        "item_id": "ci-seat",
        "quantity": 2,
        "assignee_ids": ["good"],
        "investigation_preconditions": [
            {
                "kind": "min_available",
                "item_id": "ci-seat",
                "required": 4,
                "department_id": "old",
                "available": 8,
            },
            {"kind": "below_approval_threshold", "threshold_cents": 5000, "policy_version": "old"},
        ],
    }
    state = restored(target)
    assert state["ask"]["type"] == "condition"
    assert "investigation_preconditions" not in state
    assert state["restored_condition_predicates"] == [
        {"kind": "min_available", "item_id": "ci-seat", "required": 4},
        {"kind": "below_approval_threshold"},
    ]


@pytest.mark.parametrize(
    "condition_fields",
    [
        ("restored_condition_predicates", "condition_recheck_required"),
        ("restored_condition_predicates",),
        ("restored_condition_recheck_required",),
    ],
    ids=["restored", "predicate-only", "recheck-only"],
)
def test_model_purpose_edit_preserves_restored_condition_and_lines(condition_fields):
    predicate = {"kind": "min_available", "item_id": "ci-seat", "required": 3}
    prior = restored(
        {
            "lines": [{"item_id": "ci-seat", "quantity": 3, "assignee_ids": ["good", "outside"]}],
            "purpose": "研发",
            "budget_cents": 20_000,
            "investigation_preconditions": [predicate],
        }
    )
    if "condition_recheck_required" not in condition_fields:
        prior.pop("condition_recheck_required")
        prior["lines"][0].pop("hard_condition", None)  # An older stored line.
    if "restored_condition_predicates" not in condition_fields:
        prior.pop("restored_condition_predicates")
        prior["restored_condition_recheck_required"] = True

    ops = [SetDraftMetaOp(op="set_draft_meta", purpose="夜间构建")]
    catalog = [{"item_id": "ci-seat", "name": "CI"}]
    result = reduce_procurement_draft(prior, ops, catalog=catalog)
    state = project_proposal(prior, ops, catalog, {})

    assert state["purpose"] == "夜间构建" and prior["purpose"] == "研发"
    assert (state["hard_condition"], state["intent"]) == (True, "conditional")
    assert result.hard_condition is True
    assert state["budget_cents"] == 20_000
    for key in condition_fields:
        expected = [predicate] if key == "restored_condition_predicates" else True
        assert result.draft[key] == state[key] == expected
    assert state["lines"] == result.draft["lines"] == prior["lines"]
    [line] = state["lines"]
    assert line["restore_assignees_pending"] is True
    assert not line.get("hard_condition") and line.get("reuse") != "required"


async def get_view(c, sid, who="hr"):
    return ok(await c["client"].get(f"{BASE}/{sid}", headers=auth(who)))


async def restore(c, sid, version, target, who="hr"):
    return await post(
        c, f"/{sid}/procurement-draft/restore", {"expected_version": version, "target": target}, who
    )


@pytest.mark.integration
async def test_undo_uses_effective_edit_and_active_branch(procurement):
    c, who = procurement, "hr"
    sid = await conversation(c, who)
    first = ok(await turn(c, sid, 0, "办 2 席 ci-seat，给 emp 和 peer，用于研发。", who))
    second = ok(await turn(c, sid, first["version"], "数量改为 3 席", who))
    assert second["requirement_state"]["quantity"] == 3
    question = ok(await turn(c, sid, second["version"], "这张申请提交了吗？", who))
    assert question["requirement_state"] == second["requirement_state"]
    before = await get_view(c, sid)
    selector = before["undo_restore_target"]
    assert selector == {"turn_key": first["turn_key"]}
    result = ok(await restore(c, sid, question["version"], selector))
    view = await get_view(c, sid)
    assert view["active_since_version"] == result["version"]
    assert [turn["version"] for turn in view["active_turns"]] == [result["version"]]
    assert len(view["turns"]) == 4 and view["requirement_state"]["quantity"] == 2
    assert interpreter_scoreboard(view)["lines"][0]["quantity"] == 2
    assert len(recent_turns_summary(view)) == 1 and not interpreter_scoreboard(view)["has_proposal"]


@pytest.mark.integration
async def test_restore_drops_topup_authorization_and_never_quotes_for_shortage(
    procurement, monkeypatch
):
    from core.procurement import supplier

    c, who = procurement, "hr"
    await purchased_unassigned(c)
    sid = await conversation(c, who)
    ok(
        await turn(
            c,
            sid,
            0,
            "办三席 ci-seat，优先复用，不够就补买，给 emp、peer 和 lead，用于研发用。",
            who,
        )
    )
    historical = await save(c, sid, 1, 3, ["emp", "peer", "lead"], exception_reason="历史例外")
    before = historical["requirement_state"]
    assert before["lines"][0]["topup"] == "fill"
    ok(await turn(c, sid, historical["version"], "不用补买 1 席", who))

    async def unexpected_quote(*args, **kwargs):
        pytest.fail("restore or a blocked prepare/submit requested a supplier quote")

    monkeypatch.setattr(supplier, "quote", unexpected_quote)
    result = ok(await restore(c, sid, 3, {"turn_key": historical["turn_key"]}))
    view = await get_view(c, sid)
    assert not {"draft", "topup", "topup_limit"} & view["requirement_state"].keys()
    plan = await prepare(c, sid, result["version"])
    assert plan == {
        "status": "topup_required",
        "lines": [{"item_id": "ci-seat", "quantity": 3, "reuse": 2, "purchase": 1}],
    }
    proposal = await post(
        c,
        f"/{sid}/proposals",
        {
            "proposal_key": str(uuid4()),
            "expected_version": result["version"],
            "request": {
                "text": "purchase",
                "purpose": "研发用",
                "expected_total_cents": 0,
                "lines": [
                    {"item_id": "ci-seat", "quantity": 3, "assignee_ids": ["emp", "peer", "lead"]}
                ],
            },
        },
        who,
    )
    assert proposal.status_code == 409
    assert proposal.json()["detail"] == "assistant_procurement_topup_required"


@pytest.mark.integration
async def test_workbench_rechecks_restored_shortfall_before_quote_and_submit(
    procurement, monkeypatch
):
    from core.procurement import supplier

    c, who = procurement, "hr"
    await purchased_unassigned(c)
    sid = await conversation(c, who)
    first = ok(
        await turn(c, sid, 0, "办三席 ci-seat，优先复用，不够就补买，先买后分配，用于研发", who)
    )
    historical = await save(c, sid, first["version"], 3, ["emp", "peer"], who=who)
    path = f"/{sid}/procurement-workspace"
    old = ok(await c["client"].get(BASE + path, headers=auth(who)))
    old_body = {"expected_version": old["version"], "draft": old["draft"]}
    previous = ok(await post(c, path + "/quote", old_body, who))
    assert previous["lines"][0]["purchase"] == 1
    result = ok(await restore(c, sid, historical["version"], {"turn_key": historical["turn_key"]}))

    async def unexpected_quote(*args, **kwargs):
        pytest.fail("restored workbench requested a supplier quote without fresh authorization")

    monkeypatch.setattr(supplier, "quote", unexpected_quote)
    active = ok(await c["client"].get(BASE + path, headers=auth(who)))
    assert active["version"] == result["version"]
    body = {"expected_version": active["version"], "draft": active["draft"]}
    blocked = await post(c, path + "/quote", body, who)
    assert blocked.status_code == 409
    assert blocked.json()["detail"] == "assistant_procurement_topup_required"
    blocked = await post(
        c,
        path + "/submit",
        {
            **body,
            "expected_total_cents": previous["total_cents"],
            "quotes": [previous["lines"][0]["quote"]["quote"]],
            "allocation_digest": previous["allocation_digest"],
        },
        who,
    )
    assert blocked.status_code == 409
    assert blocked.json()["detail"] == "assistant_procurement_topup_required"


@pytest.mark.integration
async def test_restore_invalidates_old_confirmation_without_submitting(procurement):
    from tests.test_d2_assistant_integration import confirm
    from tests.test_d4_procurement_integration import confirmation_input, proposal
    from tests.test_p7_procurement_integration import quote

    c = procurement
    q = ok(await quote(c, "ci-seat", 1))
    sid, plan = await proposal(
        c,
        [{"item_id": "ci-seat", "quantity": 1, "assignee_ids": ["emp"], "quote": q["quote"]}],
        q["total_cents"],
    )
    approval = await confirm(c, sid, plan)
    before = await get_view(c, sid, "emp")
    ok(await restore(c, sid, before["version"], {"initial": True}, "emp"))
    response = await post(c, f"/{sid}/submissions", confirmation_input(approval), "emp")
    assert response.status_code == 409
    after = await get_view(c, sid, "emp")
    assert not after["submissions"] and after["current_revision"] is None


@pytest.mark.integration
async def test_empty_draft_is_managed_and_keeps_current_pause(procurement):
    c = procurement
    sid = await conversation(c, "hr")
    state = ok(await turn(c, sid, 0, "办两席 ci-seat，给 emp 和 peer，用于研发", "hr"))
    empty = ok(await restore(c, sid, state["version"], {"initial": True}))
    view = await get_view(c, sid)
    assert (
        view["requirement_state"]["lines"] == []
        and view["requirement_state"]["ask"]["type"] == "item"
    )
    blocked = await post(
        c,
        f"/{sid}/proposals",
        {
            "proposal_key": str(uuid4()),
            "expected_version": empty["version"],
            "request": {
                "text": "purchase",
                "purpose": "build",
                "expected_total_cents": 0,
                "lines": [{"item_id": "ci-seat", "quantity": 1, "assignee_ids": ["emp"]}],
            },
        },
        "hr",
    )
    assert (
        blocked.status_code == 409
        and blocked.json()["detail"] == "assistant_procurement_draft_required"
    )
    ok(await turn(c, sid, empty["version"], "先别办了", "hr"))
    paused = ok(await restore(c, sid, empty["version"] + 1, {"turn_key": state["turn_key"]}))
    blocked = await post(
        c, f"/{sid}/procurement-prepare", {"expected_version": paused["version"]}, "hr"
    )
    assert (
        blocked.status_code == 409
        and blocked.json()["detail"] == "assistant_procurement_intent_withdrawn"
    )


@pytest.mark.integration
async def test_unavailable_directory_does_not_restore_and_missing_recipient_requires_answer(
    procurement, monkeypatch
):
    import apps.api.procurement as api

    c = procurement
    sid = await conversation(c, "hr")
    first = ok(await turn(c, sid, 0, "办两席 ci-seat，给 emp 和 peer，用于研发", "hr"))
    target = {"turn_key": first["turn_key"]}
    real = api.procurement_chat_directory

    async def unavailable(*args):
        raise TimeoutError

    monkeypatch.setattr(api, "procurement_chat_directory", unavailable)
    failed = await restore(c, sid, first["version"], target)
    assert (
        failed.status_code == 503
        and failed.json()["detail"] == "assistant_procurement_directory_unavailable"
    )
    assert (await get_view(c, sid))["version"] == first["version"]

    async def no_peer(*args):
        roster = await real(*args)
        return {**roster, "items": [row for row in roster["items"] if row["id"] != "peer"]}

    monkeypatch.setattr(api, "procurement_chat_directory", no_peer)
    result = ok(await restore(c, sid, first["version"], target))
    state = (await get_view(c, sid))["requirement_state"]
    assert state["assignee_ids"] == ["emp"] and state["ask"]["type"] == "assignees"
    blocked = await post(
        c, f"/{sid}/procurement-prepare", {"expected_version": result["version"]}, "hr"
    )
    assert (
        blocked.status_code == 409
        and blocked.json()["detail"] == "assistant_procurement_assignees_pending"
    )


@pytest.mark.integration
async def test_explicit_restore_outside_window_preserves_sequence(procurement):
    c = procurement
    sid = await conversation(c, "hr")
    first = ok(await turn(c, sid, 0, "办两席 ci-seat，给 emp 和 peer，用于研发", "hr"))
    next_line_seq = 110
    # Seed the equivalent of a long read-only branch. It keeps this test independent
    # of the natural-language interpreter and verifies real sealed history and CAS.
    from core.assistant.service import Conversations

    service = Conversations(c["service"])
    subject = c["subjects"]["hr"]
    async with service.approvals.connection() as conn, conn.transaction():
        for version in range(2, 53):
            state = {**first["requirement_state"], "next_line_seq": next_line_seq}
            payload = service.seal(
                subject, sid, {"content": "status question", "requirement_state": state}
            )
            await conn.execute(
                "INSERT INTO assistant_turns(session_id,turn_key,input_hash,version,content) "
                "VALUES(%s,%s,%s,%s,%s)",
                (sid, str(uuid4()), "history", version, payload),
            )
        await conn.execute("UPDATE memory_sessions SET version=52 WHERE id=%s", (sid,))
    view = await get_view(c, sid)
    assert len(view["turns"]) == 50 and first["turn_key"] not in {
        row["turn_key"] for row in view["turns"]
    }
    ok(await restore(c, sid, 52, {"turn_key": first["turn_key"]}))
    state = (await get_view(c, sid))["requirement_state"]
    assert state["lines"][0]["line_id"] == "L110" and state["next_line_seq"] == 111
