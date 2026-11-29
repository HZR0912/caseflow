"""C3 selection through assistant endpoints, PG/OPA and scripted decisions."""

from uuid import uuid4

import pytest

from tests.test_asset_inventory_integration import assets, closed, opa_server
from tests.test_d2_assistant_integration import BASE, new, ok, post
from tests.test_d3_assistant_integration import ScriptedModel, install
from tests.test_d6_personnel_integration import script, setup
from tests.test_p0_p1_http_closure import auth
from tests.test_p5_onboarding_integration import prepare_person
from tests.test_p7_procurement_integration import procurement

__all__ = ["assets", "closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration
OFFBOARDING = "请为 Trusted emp 现在办理离职"
ONBOARDING = "2027-03-01 给 Trusted peer 办入职使用 other-repo 仓库"
ORIGINAL = OFFBOARDING + "，同时" + ONBOARDING


async def route(c, text, who="hr", key=None):
    return ok(
        await c["client"].post(
            "/v1/assistant/routing",
            headers={**auth(who), "Idempotency-Key": key or str(uuid4())},
            json={"text": text},
        )
    )


async def effects(c):
    async with c["service"].connection() as conn:
        counts = await (
            await conn.execute(
                "SELECT (SELECT count(*) FROM approval_requests) AS approvals, "
                "(SELECT count(*) FROM personnel_requests) AS personnel, "
                "(SELECT count(*) FROM background_jobs) AS jobs, "
                "(SELECT count(*) FROM assistant_proposals) AS proposals, "
                "(SELECT count(*) FROM assistant_submissions) AS submissions, "
                "(SELECT count(*) FROM assistant_onboarding_batches) AS onboarding_batches"
            )
        ).fetchone()
    return counts, c["store"].snapshot(c["tenant"])


@pytest.mark.parametrize("fault", [None, "foreign_time", "foreign_person"])
async def test_choice_builds_only_selected_personnel_draft(assets, fault):
    c = assets
    await setup(c)
    await prepare_person(c, "peer", username="c3_peer")
    before = await effects(c)

    def decision(context):
        if fault == "foreign_person" and not context["observations"]:
            return dict(intent="offboarding", queries=[dict(tool="people", query="Trusted peer")])
        value = script(context)
        if fault == "foreign_time" and "personnel_goal" in value:
            value["personnel_goal"]["effective_text"] = "2027-03-01"
        return value

    model = ScriptedModel(decision)
    install(c, model)
    routed = await route(c, ORIGINAL)
    assert routed["candidates"] == ["offboarding", "onboarding"]
    assert routed["usage"]["model_calls"] == 0
    assert await route(c, ORIGINAL, key=routed["routing_key"]) == routed
    sid = await new(c, "offboarding", who="hr")
    turn = dict(
        turn_key=str(uuid4()),
        expected_version=0,
        content=ORIGINAL,
        routing_key=routed["routing_key"],
    )
    saved = ok(await post(c, f"/{sid}/turns", turn, "hr"))
    result = ok(
        await post(c, f"/{sid}/runs", dict(turn_key=turn["turn_key"], expected_version=1), "hr")
    )
    view = ok(await c["client"].get(BASE + "/" + sid, headers=auth("hr")))
    assert view["turns"][0]["content"] == ORIGINAL
    assert view["turns"][0]["selected_content"] == OFFBOARDING
    assert await effects(c) == before
    assert not saved["business_clarification"]
    assert routed["can_scope_choice"] is True
    assert model.contexts and all(ctx["user"]["content"] == OFFBOARDING for ctx in model.contexts)
    if fault:
        assert result["status"] == "waiting"
        assert (
            result["result"]["reason"]
            == {
                "foreign_time": "assistant_personnel_time_span_unproven",
                "foreign_person": "assistant_person_unproven",
            }[fault]
        )
        assert not result["result"].get("decision")
        if fault == "foreign_person":
            assert not result["result"]["observations"]
    else:
        assert result["status"] == "completed", result["result"]["reason"]
        draft = result["result"]["decision"]["personnel_draft"]
        assert draft["request"]["target_person_id"] == "emp"
        assert draft["request"]["text"] == OFFBOARDING
        assert draft["request"]["proposed_effective_at"]
        assert "other-repo" not in str(draft)
        await check_next_turn_and_replay(c, sid, turn, model)
        assert await effects(c) == before


async def check_next_turn_and_replay(c, sid, turn, first_model):
    turns = f"/{sid}/turns"
    runs = f"/{sid}/runs"
    second = dict(turn_key=str(uuid4()), expected_version=1, content="请再核对日期")
    ok(await post(c, turns, second, "hr"))
    replay = ok(await post(c, turns, turn, "hr"))
    assert replay == {"turn_key": turn["turn_key"], "version": 1, "replayed": True}
    changed = await post(c, turns, {**turn, "content": ORIGINAL + "。"}, "hr")
    assert changed.status_code == 409
    assert changed.json()["detail"] == "assistant_turn_key_payload_mismatch"
    model = ScriptedModel([dict(intent="offboarding", questions=["effective_date"])])
    calls = len(first_model.contexts)
    old_run = ok(await post(c, runs, dict(turn_key=turn["turn_key"], expected_version=1), "hr"))
    assert old_run["status"] == "stale"
    assert len(first_model.contexts) == calls
    install(c, model)
    result = ok(await post(c, runs, dict(turn_key=second["turn_key"], expected_version=2), "hr"))
    assert result["status"] == "completed", result
    assert model.contexts[0]["history"] == [OFFBOARDING]
    view = ok(await c["client"].get(BASE + "/" + sid, headers=auth("hr")))
    assert [t["content"] for t in view["turns"]] == [ORIGINAL, second["content"]]
    assert view["turns"][0]["selected_content"] == OFFBOARDING
    assert "selected_content" not in view["turns"][1]


@pytest.mark.parametrize(
    "text",
    [
        "张三离职同时给李四办入职",
        "张三离职，同时给他办入职",
        "张三离职，同时她明天入职",
        "张三离职，同时给李四办入职都在明天",
        "张三离职不是现在要办，李四入职",
    ],
)
async def test_unseparable_or_dependent_choice_stops_before_draft(assets, text):
    c = assets
    await setup(c)
    model = ScriptedModel([])
    install(c, model)
    before = await effects(c)
    routed = await route(c, text)
    assert routed["can_scope_choice"] is False
    sid = await new(c, "offboarding", who="hr")
    turn = dict(
        turn_key=str(uuid4()),
        expected_version=0,
        content=text,
        routing_key=routed["routing_key"],
    )
    response = await post(c, f"/{sid}/turns", turn, "hr")
    assert response.status_code == 422
    assert response.json()["detail"] == "assistant_routing_choice_requires_clarification"
    run = await post(c, f"/{sid}/runs", dict(turn_key=turn["turn_key"], expected_version=1), "hr")
    assert run.status_code == 409
    assert run.json()["detail"] == "assistant_version_conflict_reload_required"
    view = ok(await c["client"].get(BASE + "/" + sid, headers=auth("hr")))
    assert view["turns"] == []
    assert model.contexts == []
    assert await effects(c) == before


async def test_choice_key_must_match_owner_text_business_and_first_turn(assets):
    c = assets
    await setup(c)
    before = await effects(c)
    routed = await route(c, ORIGINAL)
    other_owner = await route(c, ORIGINAL, who="emp")
    wrong_business = await route(c, "给 Trusted peer 办入职；给 Trusted emp 转岗")
    offboarding = await new(c, "offboarding", who="hr")
    onboarding = await new(c, "onboarding", who="hr")
    turn = dict(
        turn_key=str(uuid4()),
        expected_version=0,
        content=ORIGINAL,
        routing_key=routed["routing_key"],
    )
    for sid, body in [
        (offboarding, {**turn, "content": ORIGINAL.replace("Trusted emp", "Trusted other")}),
        (offboarding, {**turn, "routing_key": str(uuid4())}),
        (offboarding, {**turn, "routing_key": other_owner["routing_key"]}),
        (
            offboarding,
            {
                **turn,
                "routing_key": wrong_business["routing_key"],
                "content": "给 Trusted peer 办入职；给 Trusted emp 转岗",
            },
        ),
        (offboarding, {**turn, "routing_key": (await route(c, OFFBOARDING))["routing_key"]}),
        (onboarding, {**turn, "facts": {"selected_person_id": "emp"}}),
    ]:
        response = await post(c, f"/{sid}/turns", body, "hr")
        assert response.status_code == 409, response.text
    ordinary = dict(turn_key=str(uuid4()), expected_version=0, content=OFFBOARDING)
    ok(await post(c, f"/{offboarding}/turns", ordinary, "hr"))
    assert ok(await post(c, f"/{offboarding}/turns", ordinary, "hr"))["replayed"]
    response = await post(c, f"/{offboarding}/turns", {**turn, "expected_version": 1}, "hr")
    assert response.status_code == 409
    assert response.json()["detail"] == "assistant_routing_choice_requires_first_turn"
    assert await effects(c) == before


async def test_onboarding_choice_keeps_trusted_template_and_ignores_foreign_fields(procurement):
    from tests.test_d5_onboarding_integration import setup as setup_onboarding

    c = procurement
    await setup_onboarding(c)
    before = await effects(c)
    selected = "给 Trusted peer 办入职"
    text = "给 Trusted emp 办离职 2027-03-01 生效 仓库改为foreign-repo；" + selected

    def decision(context):
        observations = context["observations"]
        if not observations:
            return dict(intent="onboarding", queries=[dict(tool="people", query="Trusted peer")])
        person = observations[0]["items"][0]["ref"]
        if len(observations) == 1:
            return dict(intent="onboarding", queries=[dict(tool="templates", ref=person)])
        template = observations[1]["items"][0]["ref"]
        return dict(
            intent="onboarding",
            candidate=dict(action="prepare_onboarding", evidence=[person, template]),
        )

    model = ScriptedModel(decision)
    sid, result = await choose_and_run(c, "onboarding", text, model)
    assert result["status"] == "completed", result
    assert all(ctx["user"]["content"] == selected for ctx in model.contexts)
    payload = result["result"]
    assert payload["decision"]["candidate"]["action"] == "prepare_onboarding"
    person, template = [o["items"][0]["data"] for o in payload["observations"]]
    assert person["person_id"] == template["person_id"] == "peer"
    assert template["repo_id"] == c["refs"]["front", "repo_id"]
    options = ok(await c["client"].get(BASE + f"/{sid}/onboarding-options", headers=auth("hr")))
    assert options["suggested_person_ids"] == ["peer"]
    assert not options["interpretation"]["proposed"]
    assert await effects(c) == before


@pytest.mark.parametrize("item", ["sandbox-seat", "ci-seat"])
async def test_procurement_choice_checks_catalog_against_its_clause(procurement, item):
    c = procurement
    before = await effects(c)
    text = "给 Trusted emp 办离职并回收 ci-seat；采购1席 sandbox-seat 用于验收"

    def decision(context):
        if not context["observations"]:
            return dict(intent="procurement", queries=[dict(tool="catalog", query=item)])
        return dict(intent="procurement", questions=["confirm_business_fields"])

    _, result = await choose_and_run(c, "procurement", text, ScriptedModel(decision))
    payload = result["result"]
    if item == "sandbox-seat":
        assert result["status"] == "completed", result
        assert [i["data"]["item_id"] for i in payload["observations"][0]["items"]] == [item]
    else:
        assert result["status"] == "waiting"
        assert payload["reason"] == "assistant_goal_item_unproven"
        assert not payload["observations"]
    assert await effects(c) == before


async def choose_and_run(c, business, text, model):
    install(c, model)
    routed = await route(c, text)
    assert routed["can_scope_choice"] is True
    sid = await new(c, business, who="hr")
    turn = dict(
        turn_key=str(uuid4()),
        expected_version=0,
        content=text,
        routing_key=routed["routing_key"],
    )
    saved = ok(await post(c, f"/{sid}/turns", turn, "hr"))
    result = ok(
        await post(
            c,
            f"/{sid}/runs",
            dict(turn_key=turn["turn_key"], expected_version=saved["version"]),
            "hr",
        )
    )
    return sid, result
