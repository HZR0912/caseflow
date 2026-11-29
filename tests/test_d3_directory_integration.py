"""Real authorized directory beyond response caps; explicit model doubles only."""

from uuid import uuid4

import pytest
from core.assistant.protocol import Search
from core.assistant.queries import ReadTools
from core.assistant.service import Conversations

from tests.test_d2_assistant_integration import new, ok, post
from tests.test_d3_assistant_integration import ScriptedModel, input_turn, install, run
from tests.test_p0_p1_http_closure import auth, closed, opa_server

__all__ = ["closed", "opa_server"]
pytestmark = pytest.mark.integration


async def large_directory(c):
    org = ok(await c["client"].get("/v1/memory/organization", headers=auth("admin")))
    org["expected_version"] = org.pop("version")
    org["members"].extend(
        {"id": f"d3person{i:03}", "department_id": "front", "manager_id": "lead"}
        for i in range(105)
    )
    ok(await c["client"].put("/v1/memory/organization", headers=auth("admin"), json=org))


async def test_large_authorized_directory_targeted_search_finds_later_row(closed):
    c = closed
    await large_directory(c)
    sid = await new(c, "offboarding", "lead")
    tools = ReadTools(Conversations(c["service"]), c["subjects"]["lead"], sid, None, c["holder"][0])
    broad = await tools.call(Search(tool="people"), [])
    assert not broad["complete"] and len(broad["items"]) == 40
    assert all(p["person_id"] != "d3person104" for p in broad["items"])
    narrow = await tools.call(Search(tool="people", query="d3person104"), [])
    assert narrow["complete"] and [p["person_id"] for p in narrow["items"]] == ["d3person104"]
    denied = await tools.call(Search(tool="people", query="back_emp"), [])
    assert denied["items"] == []


async def test_homonyms_beyond_visible_segment_and_explicit_choice(closed):
    from tests.test_p5_onboarding_integration import prepare_person

    c = closed
    await large_directory(c)
    for i in range(42):
        await prepare_person(c, f"d3person{i:03}", username=f"d3_page_{i}")
    # Owned synthetic HR fixtures: arrange same-name rows across the 40-item output boundary.
    async with c["service"].connection() as conn:
        await conn.execute(
            "UPDATE hr_personnel_records SET display_name='Same Name' WHERE tenant=%s",
            (c["tenant"],),
        )
    sid = await new(c, "onboarding", "hr")

    def script(ctx):
        if not ctx["observations"]:
            return {"intent": "onboarding", "queries": [{"tool": "people", "query": "Same Name"}]}
        return {
            "intent": "onboarding",
            "facts": [{"field": "person", "source": "e1.0", "source_field": "person_id"}],
            "questions": ["confirm_business_fields"],
        }

    install(c, ScriptedModel(script))

    async def investigate(version, facts):
        key = str(uuid4())
        ok(
            await post(
                c,
                f"/{sid}/turns",
                {
                    "turn_key": key,
                    "expected_version": version,
                    "content": "Same Name",
                    "facts": facts,
                },
                "hr",
            )
        )
        return ok(
            await post(c, f"/{sid}/runs", {"turn_key": key, "expected_version": version + 1}, "hr")
        )

    first = await investigate(0, {})
    assert not first["result"]["observations"][0]["complete"]
    assert first["result"]["decision"]["facts"] == []
    choices = first["result"]["decision"]["choices"]
    assert 1 < len(choices) <= 40
    assert all(choice["person_id"] != "d3person041" for choice in choices)
    second = await investigate(1, {"selected_person_id": "d3person000"})
    assert second["result"]["decision"]["facts"][0]["value"] == "d3person000"
    third = await investigate(2, {"selected_person_id": "forged"})
    assert third["status"] == "waiting" and third["result"]["decision"] is None
    tools = ReadTools(Conversations(c["service"]), c["subjects"]["hr"], sid, None, c["holder"][0])
    narrow = await tools.call(Search(tool="people", query="d3person041"), [])
    assert narrow["complete"] and len(narrow["items"]) == 1


async def test_reference_failure_persists_safe_diagnostic_and_original_key(closed):
    from tests.test_p5_onboarding_integration import prepare_person

    c = closed
    await prepare_person(c, "emp", username="diagnostic_synthetic")

    def script(ctx):
        if not ctx["observations"]:
            return {"intent": "onboarding", "queries": [{"tool": "people"}]}
        return {
            "intent": "onboarding",
            "questions": ["confirm_business_fields"],
            "facts": [{"field": "start_date", "source": "e1.0", "source_field": "start_date"}],
        }

    model = ScriptedModel(script)
    install(c, model)
    sid = await new(c, "onboarding")
    body = await input_turn(c, sid)
    result = await run(c, sid, body)
    assert result["status"] == "waiting"
    diagnostic = result["result"]["diagnostic"]
    assert diagnostic["path"] == "facts[0].source_field"
    assert diagnostic["expected_relation"] == "person/employment_start"
    repeated = await run(c, sid, body)
    assert repeated["result"]["diagnostic"] == diagnostic
    assert repeated["usage"]["model_calls"] == 2


async def test_legacy_candidate_restore_requires_new_evidence_without_paid_replay(closed):
    c = closed
    model = ScriptedModel([{"intent": "offboarding", "questions": ["effective_date"]}])
    install(c, model)
    sid = await new(c)
    body = await input_turn(c, sid)
    result = await run(c, sid, body)
    assert result["status"] == "completed"
    conversations = Conversations(c["service"])
    async with c["service"].connection() as conn:
        row = await (
            await conn.execute(
                "SELECT payload FROM assistant_runs WHERE session_id=%s AND turn_key=%s",
                (sid, body["turn_key"]),
            )
        ).fetchone()
        payload = conversations.open(c["subjects"]["emp"], sid, row["payload"])
        payload.pop("schema_version")
        await conn.execute(
            "UPDATE assistant_runs SET payload=%s WHERE session_id=%s AND turn_key=%s",
            (conversations.seal(c["subjects"]["emp"], sid, payload), sid, body["turn_key"]),
        )
    recovered = await run(c, sid, body)
    assert recovered["status"] == "waiting"
    assert recovered["result"]["reason"] == "assistant_evidence_schema_changed"
    assert recovered["result"]["decision"] is None
    assert recovered["usage"]["model_calls"] == 1
