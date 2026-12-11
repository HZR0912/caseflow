"""L04 intake over the isolated PG fixture, actual OPA, and the supplier API."""

import json

import httpx
import pytest
from core.policy.opa_client import PolicyClient
from core.procurement.intake import directory_people

from tests.test_d2_assistant_integration import ok
from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p5_onboarding_integration import prepare_person
from tests.test_p7_procurement_integration import procurement
from tests.test_procurement_interpreter_integration import (
    ScriptedInterpreterModel,
    install_interpreter,
    proposal,
)

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration
FIRST = "帮我给 emp 采购 1 席 ci-seat，使用人是：emp。"
CONFLICT = "把已有 ci-seat 改成 2 席，同时删除 ci-seat；软件采购审批金额门槛是多少？"


async def intake(c, text, *, actor="lead", key=None, unified=True, context=None):
    body = {"content": text, "unified": unified}
    if key:
        body["intake_key"] = key
    if context is not None:
        body["context"] = context
    response = await c["client"].post(
        "/v1/assistant/procurement-intake", headers=auth(actor), json=body
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize(
    "text,purpose",
    [
        ("先买后分配，采购2席 CI 并发席位", None),
        ("采购2席 CI 并发席位，用途：研发构建，预算200元，先买后分配", "研发构建"),
    ],
)
async def test_rules_intake_requires_catalog_match(procurement, text, purpose):
    before = await effects(procurement)
    result = await intake(procurement, text, unified=False)
    assert (result["intent"], result["status"]) == ("start", "clarify"), result
    assert not result["requirement"].get("item_id") and not result["requirement"].get("lines")
    assert result["ask"]["type"] == "item"
    assert "ci-seat" in {option["value"] for option in result["ask"]["options"]}
    assert result["requirement"].get("purpose") == purpose
    if purpose is not None:
        identified = await intake(procurement, "ci-seat", unified=False, context=[text])
        assert identified["status"] == "ready", identified
        requirement = identified["requirement"]
        assert (requirement["item_id"], requirement["quantity"]) == ("ci-seat", 2)
        assert (requirement["purpose"], requirement["budget_cents"]) == (purpose, 20000)
    assert await effects(procurement) == before


async def test_rules_deferred_assignment_requires_purpose(procurement):
    before = await effects(procurement)
    text = "先买后分配，采购 2 席 ci-seat"
    result = await intake(procurement, text, unified=False)
    assert (result["intent"], result["status"]) == ("start", "clarify"), result
    assert result["ask"]["type"] == "purpose"
    assert result["requirement"]["deferred_assignment"] is True
    assert not result["requirement"].get("purpose")

    for result in (
        await intake(procurement, text + "，用途：研发构建，预算200元", unified=False),
        await intake(procurement, "用途：研发构建", unified=False, context=[text]),
    ):
        assert (result["intent"], result["status"]) == ("start", "ready"), result
        assert result["ask"] is None
        requirement = result["requirement"]
        assert (requirement["item_id"], requirement["quantity"], requirement["purpose"]) == (
            "ci-seat",
            2,
            "研发构建",
        )
        assert requirement["deferred_assignment"] is True
    assert await effects(procurement) == before


async def test_rules_deferred_assignment_does_not_bypass_admission(procurement):
    before = await effects(procurement)
    result = await intake(
        procurement, "先买后分配，采购 2 席 ci-seat", actor="intern", unified=False
    )
    assert (result["status"], result["reason"]) == ("forbidden", "procurement_admission_denied")
    assert result["requirement"] == {} and not result.get("intake_key")
    assert await effects(procurement) == before


async def capabilities(c, actor="lead"):
    result = ok(await c["client"].get("/v1/workspace/capabilities", headers=auth(actor)))
    return result["businesses"]["procurement"]


async def effects(c):
    async with c["service"].connection() as conn:
        counts = await (
            await conn.execute(
                "SELECT (SELECT count(*) FROM approval_requests) AS requests, "
                "(SELECT count(*) FROM memory_sessions) AS sessions, "
                "(SELECT count(*) FROM assistant_turns) AS turns, "
                "(SELECT count(*) FROM assistant_proposals) AS proposals, "
                "(SELECT count(*) FROM assistant_submissions) AS submissions, "
                "(SELECT count(*) FROM procurement_operations) AS operations"
            )
        ).fetchone()
    return counts, c["store"].snapshot(c["tenant"])


def add_line(recipient):
    return proposal(
        {"op": "add_line", "item_id": "ci-seat", "quantity": 1, "recipients": [recipient]}
    )


@pytest.mark.parametrize("scripted", [False, True], ids=["rules", "interpreter"])
async def test_l04_lead_clarifies_conflict_preserves_draft_and_withdraws(procurement, scripted):
    c = procurement
    subject = c["subjects"]["lead"]
    assert (subject.id, subject.role, subject.department_id) == ("lead", "team_lead", "front")
    for person in ("lead", "emp"):
        await prepare_person(c, person, username=f"proc_{person}")
    async with c["service"].connection() as conn:
        member, rows = await directory_people(conn, subject)
        assert member["active"] and member["is_lead"]
        mapping = next(row["mappings"] for row in rows if row["id"] == "emp")
        assert len(mapping) == 1 and mapping[0][2] == "front"
    assert (await capabilities(c))["can_start"]
    before = await effects(c)
    if scripted:
        model = ScriptedInterpreterModel(
            [
                add_line("emp"),
                proposal(
                    {"op": "update_line", "target_item_id": "ci-seat", "quantity": 2},
                    {"op": "remove_line", "target_item_id": "ci-seat"},
                ),
                proposal({"op": "set_draft_meta", "purpose": "研发构建"}),
            ]
        )
        install_interpreter(c, model)
    first = await intake(c, FIRST)
    assert (first["intent"], first["status"], first["ask"]["type"]) == (
        "start",
        "clarify",
        "purpose",
    ), first
    line = first["requirement"]["lines"][0]
    assert (line["item_id"], line["quantity"], line["assignee_ids"]) == ("ci-seat", 1, ["emp"])
    key = first["intake_key"]
    conflict = await intake(c, CONFLICT, key=key)
    assert conflict["status"] == "clarify" and conflict["action"] == "reply", conflict
    assert "冲突" in conflict["reply"] and not conflict.get("intake_key")
    assert conflict["inquiry"]["topic"] == "policy"
    assert await effects(c) == before
    completed = await intake(c, "用途是研发构建。", key=key)
    assert completed["status"] == "ready", completed
    (retained,) = completed["requirement"]["lines"]
    assert (retained["item_id"], retained["quantity"], retained["assignee_ids"]) == (
        "ci-seat",
        1,
        ["emp"],
    )
    withdrawn = await intake(c, "取消本次采购", key=completed["intake_key"])
    assert (withdrawn["intent"], withdrawn["action"]) == ("withdrawn", "reply")
    assert withdrawn["requirement"] == {} and not withdrawn.get("intake_key")
    assert await effects(c) == before


@pytest.mark.parametrize(
    "case,actor,recipient,reason",
    [
        ("cross_department", "other", "emp", "procurement_recipient_scope_blocked"),
        ("inactive_recipient", "lead", "emp", "procurement_recipient_scope_blocked"),
        ("unentitled_actor", "intern", "intern", "procurement_admission_denied"),
    ],
)
async def test_l04_permission_boundaries(procurement, case, actor, recipient, reason):
    c = procurement
    if case == "inactive_recipient":
        async with c["service"].connection() as conn:
            await conn.execute(
                "UPDATE org_members SET active=false WHERE tenant=%s AND id='emp'", (c["tenant"],)
            )
    before = await effects(c)
    result = await intake(
        c, f"帮我采购 1 席 ci-seat，用于研发构建。使用人是：{recipient}。", actor=actor
    )
    assert (result["status"], result["reason"]) == ("forbidden", reason), result
    assert result["requirement"] == {} and not result.get("intake_key")
    assert await effects(c) == before


async def test_l04_interpreter_recipient_cannot_enlarge_scope(procurement):
    c = procurement
    install_interpreter(c, ScriptedInterpreterModel([add_line("back_emp")]))
    before = await effects(c)
    # Grounded in the text as a reference, but not in an actual recipient slot.
    result = await intake(c, FIRST + " Reference: back_emp.")
    assert (result["status"], result.get("reason")) == (
        "forbidden",
        "procurement_interpreted_recipient_blocked",
    ), result
    assert "back_emp" not in str(result)
    assert result["requirement"] == {} and not result.get("intake_key")
    assert await effects(c) == before


@pytest.mark.parametrize("http_status", [401, 403])
async def test_l04_supplier_catalog_failure_is_not_actor_denial(
    procurement, monkeypatch, http_status
):
    c = procurement
    before = await effects(c)

    def reject(request):
        assert request.url.path == "/v1/money/catalog"
        return httpx.Response(http_status, json={"detail": "internal test supplier reason"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reject)) as provider:
        monkeypatch.setattr(c["api"].state, "supplier_client", provider)
        result = await intake(c, FIRST)
    assert (result["status"], result["reason"]) == (
        "unavailable",
        "procurement_catalog_unavailable",
    )
    assert "internal test supplier reason" not in str(result)
    assert result["requirement"] == {} and not result.get("intake_key")
    assert await effects(c) == before


async def test_l04_policy_outage_is_not_a_permission_denial(procurement, monkeypatch):
    c = procurement
    before = await effects(c)

    def offline(request):
        raise httpx.ConnectError("isolated policy outage", request=request)

    url = c["holder"][0].opa_url
    async with httpx.AsyncClient(base_url=url, trust_env=False) as opa:

        async def approval_policy_offline(request):
            if json.loads(request.content)["input"]["action"] == "approval.create":
                return offline(request)
            return await opa.send(request)

        async with httpx.AsyncClient(
            base_url=url, transport=httpx.MockTransport(approval_policy_offline)
        ) as transport:
            monkeypatch.setattr(c["service"], "policy", PolicyClient(url, client=transport))
            capability = await capabilities(c)
            assert not capability["can_start"]
            assert capability["reason_code"] == "procurement_policy_unavailable"

    async with httpx.AsyncClient(base_url=url, transport=httpx.MockTransport(offline)) as transport:
        monkeypatch.setattr(c["service"], "policy", PolicyClient(url, client=transport))
        result = await intake(c, FIRST)
    assert (result["status"], result["reason"]) == ("unavailable", "procurement_policy_unavailable")
    assert result["requirement"] == {} and not result.get("intake_key")
    assert await effects(c) == before


@pytest.mark.parametrize("scripted", [False, True], ids=["rules", "interpreter-guessed-sku"])
async def test_unknown_products_never_substitute_ci_seat_and_affirmative_never_submits(
    procurement, scripted
):
    c = procurement
    before = await effects(c)
    if scripted:

        def guess_script(context):
            text = context["utterance"]
            if "CI 并发席位" in text or "未知超算软件" in text:
                # Even if the model hallucinates ci-seat for fictional product names,
                # server grounding must drop the ungrounded SKU and ask the user to choose.
                return proposal(
                    dict(op="add_line", item_id="ci-seat", quantity=2),
                    dict(
                        op="set_draft_meta",
                        deferred_assignment=True,
                        purpose="研发构建" if "研发构建" in text else None,
                    ),
                )
            if "ci-seat" in text:
                return proposal(
                    dict(op="add_line", item_id="ci-seat", quantity=2),
                    dict(op="set_draft_meta", deferred_assignment=True),
                )
            return proposal(dict(op="clarify_needed"))

        install_interpreter(c, ScriptedInterpreterModel(guess_script))

    unified = scripted
    first = await intake(c, "先买后分配，采购2席 CI 并发席位", unified=unified)
    assert first["status"] == "clarify", first
    assert first["ask"]["type"] == "item", first
    assert "ci-seat" in {opt["value"] for opt in first["ask"]["options"]}
    assert not first["requirement"].get("item_id")
    assert not any(line.get("item_id") for line in first["requirement"].get("lines") or [])

    second = await intake(c, "先买后分配，采购2席未知超算软件，用于研发构建。", unified=unified)
    assert second["status"] == "clarify", second
    assert second["ask"]["type"] == "item", second
    assert "ci-seat" in {opt["value"] for opt in second["ask"]["options"]}
    assert not second["requirement"].get("item_id")
    assert not any(line.get("item_id") for line in second["requirement"].get("lines") or [])

    third = await intake(c, "先买后分配，采购2席 ci-seat", unified=unified)
    assert third["status"] == "clarify", third
    assert third["ask"]["type"] == "purpose", third
    if unified:
        assert third.get("intake_key"), third
    else:
        assert "intake_key" not in third, third

    fourth = await intake(
        c,
        "用于下季度研发持续集成构建",
        unified=unified,
        key=third["intake_key"] if unified else None,
        context=None if unified else ["先买后分配，采购2席 ci-seat"],
    )
    assert fourth["status"] == "ready", fourth
    assert fourth["requirement"]["item_id"] == "ci-seat"
    assert fourth["requirement"]["quantity"] == 2
    assert fourth["requirement"]["deferred_assignment"] is True
    assert fourth["requirement"]["purpose"] == "下季度研发持续集成构建"

    aff = await intake(c, "好的", unified=unified)
    assert aff["status"] == "not_handled", aff
    assert await effects(c) == before
