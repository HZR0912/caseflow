"""Model-visible source relationships; synthetic observations, no paid requests."""

import json
from types import SimpleNamespace

import pytest
from core.assistant.evidence import FACT_SOURCES, EvidenceError
from core.assistant.model import ConfiguredModel
from core.assistant.protocol import Decision
from core.assistant.reasoning import project
from jsonschema import Draft202012Validator

from tests.test_d3_evidence_links import observations


def model_prompt(context):
    model = ConfiguredModel(
        SimpleNamespace(planning_providers=[SimpleNamespace(name="none", model="none")])
    )
    body, _ = model.envelope(context)
    return body["messages"][0]["content"]


def model_schema(context):
    text = model_prompt(context)
    schema, _ = json.JSONDecoder().raw_decode(text[text.index("{") :])
    Draft202012Validator.check_schema(schema)
    return schema


@pytest.mark.parametrize("structured", [True, False])
def test_procurement_quote_tool_matches_draft_mode(structured):
    context = {"business": "procurement", "limits": {"remaining_model_calls": 2}}
    if structured:
        context["procurement_quote_enabled"] = False
    schema = model_schema(context)
    items = schema["properties"]["queries"]["items"]
    validator = Draft202012Validator(schema)
    quote = {"intent": "procurement", "queries": [{"tool": "quote", "ref": "e1.0", "quantity": 2}]}
    assert validator.is_valid(quote) is not structured
    assert ("Quote" in schema["$defs"]) is not structured
    assert ("quote" in items["discriminator"]["mapping"]) is not structured
    assert validator.is_valid(
        {"intent": "procurement", "queries": [{"tool": "licenses", "ref": "e1.0"}]}
    )
    prompt = model_prompt(context)
    assert ("目录后将所需licenses与quote查询同批发出" in prompt) is not structured
    if structured:
        assert "禁止调用quote" in prompt
        assert "正式报价由用户确认右侧采购草稿后触发" in prompt


def visible(context):
    return Draft202012Validator(model_schema(context)["$defs"]["Fact"])


@pytest.mark.parametrize("business", ["procurement", "onboarding"])
@pytest.mark.parametrize("field", ["quantity", "purpose"])
def test_quote_cannot_supply_user_requirements_in_visible_schema_or_server(business, field):
    obs = observations()
    fact = dict(field=field, source="e2.0", source_field=field)
    validator = visible(dict(business=business, user={"facts": {}}, observations=obs))
    assert not validator.is_valid(fact)
    decision = Decision(intent=business, facts=[fact], questions=["missing_evidence"])
    with pytest.raises(EvidenceError) as exc:
        project(decision, business, {"facts": {}}, obs)
    assert exc.value.diagnostic["actual_relation"] == "field_kind_mismatch"


@pytest.mark.parametrize(
    "field,value",
    [
        ("quantity", 2),
        ("purpose", "研发构建"),
        ("start_date", "2026-11-09"),
        ("end_date", "2026-11-10"),
    ],
)
def test_only_saved_user_fields_can_be_cited_without_changing_values(field, value):
    fact = dict(field=field, source="user", source_field=field)
    user = {"facts": {field: value, "selected_person_id": "synthetic-person"}}
    context = dict(business="procurement", user=user, observations=[])
    validator = visible(context)
    assert validator.is_valid(fact)
    assert not validator.is_valid({**fact, "source_field": "item_id"})
    assert not validator.is_valid(dict(field="person", source="user", source_field="person_id"))
    # Selection is absent here: this test isolates source resolution, not identity selection.
    result = project(
        Decision(intent="procurement", facts=[fact], questions=["missing_evidence"]),
        "procurement",
        {"facts": {field: value}},
        [],
    )
    assert result["facts"][0]["value"] == value
    assert not visible(dict(business="procurement", user={"facts": {}}, observations=[])).is_valid(
        fact
    )


@pytest.mark.parametrize("field,relation", list(FACT_SOURCES.items()))
def test_observed_field_kind_and_source_field_must_match(field, relation):
    kind, source_field = relation
    from datetime import UTC, datetime, timedelta

    data = {source_field: "2026-11-09" if "date" in field else "synthetic-value"}
    if kind == "person":
        data.setdefault("person_id", "synthetic-person")
    obs = [
        dict(
            ref="e8",
            complete=True,
            tool="synthetic-source",
            query={},
            expires_at=(datetime.now(UTC) + timedelta(minutes=2)).isoformat(),
            items=[dict(ref="e8.0", kind=kind, data=data)],
        )
    ]
    fact = dict(field=field, source="e8.0", source_field=source_field)
    validator = visible(dict(business="onboarding", user={"facts": {}}, observations=obs))
    assert validator.is_valid(fact)
    assert not validator.is_valid({**fact, "source": "e8.1"})
    assert not validator.is_valid({**fact, "source_field": "quantity"})
    result = project(
        Decision(intent="onboarding", facts=[fact], questions=["missing_evidence"]),
        "onboarding",
        {"facts": {}},
        obs,
    )
    assert result["facts"][0]["value"] == data[source_field]
    obs[0]["items"][0]["data"][source_field] = None
    assert not visible(dict(business="onboarding", user={"facts": {}}, observations=obs)).is_valid(
        fact
    )


def test_unsaved_literal_goal_and_fresh_two_seat_quote_remain_usable():
    obs = observations()
    context = dict(
        business="procurement",
        observations=obs,
        user=dict(facts={}, content="改成两席持续集成工具，用于研发构建。"),
    )
    raw = dict(
        intent="procurement",
        facts=[dict(field="item", source="e1.0", source_field="item_id")],
        procurement_goal=dict(quantity_text="两席", purpose_text="研发构建", items=["e1.0"]),
        candidate=dict(
            action="prepare_procurement",
            evidence=["e1.0", "e2.0"],
            lines=[dict(item="e1.0", quantity=2, quote="e2.0")],
        ),
    )
    validator = visible(context)
    assert all(validator.is_valid(fact) for fact in raw["facts"])
    assert not validator.is_valid(dict(field="quantity", source="user", source_field="quantity"))
    result = project(Decision.model_validate(raw), "procurement", context["user"], obs)
    assert result["procurement_draft"]["quantity"] == 2
    assert result["procurement_draft"]["purpose"] == "研发构建"
    assert result["candidate"]["lines"][0]["quote"]["quantity"] == 2
    assert context["user"]["facts"] == {}


@pytest.mark.parametrize("business", ["procurement", "onboarding"])
def test_candidate_cannot_cite_a_nonexistent_child_of_an_empty_observation(business):
    from core.errors import ApprovalError

    obs = observations()
    required = ["e1.0", "e2.0"]
    if business == "onboarding":
        for number, kind in [(4, "person"), (5, "template")]:
            obs.append(
                dict(
                    ref=f"e{number}",
                    expires_at=obs[0]["expires_at"],
                    complete=True,
                    items=[
                        dict(
                            ref=f"e{number}.0",
                            kind=kind,
                            data={"person_id": "synthetic-person"},
                        )
                    ],
                )
            )
            required.append(f"e{number}.0")
    context = dict(business=business, user={"facts": {"quantity": 2}}, observations=obs)
    validator = Draft202012Validator(model_schema(context))
    raw = dict(
        intent=business,
        candidate=dict(
            action="prepare_procurement" if business == "procurement" else "prepare_onboarding",
            evidence=[*required, "e3.0"],
        ),
    )
    assert not validator.is_valid(raw)
    with pytest.raises(ApprovalError) as exc:
        project(Decision.model_validate(raw), business, context["user"], obs)
    assert exc.value.detail == "assistant_citation_unproven"
    # The complete empty group is real evidence; its nonexistent child is not.
    raw["candidate"]["evidence"][-1] = "e3"
    assert validator.is_valid(raw)
    if business == "procurement":
        assert project(Decision.model_validate(raw), business, context["user"], obs)["candidate"]


def test_no_observations_cannot_supply_candidate_citations():
    validator = Draft202012Validator(
        model_schema(dict(business="procurement", user={"facts": {}}, observations=[]))
    )
    assert not validator.is_valid(
        dict(intent="procurement", candidate=dict(action="request_quote", evidence=["e1"]))
    )


@pytest.mark.parametrize(
    "evidence,reason",
    [
        (["e1", "e2"], "assistant_person_unproven"),
        (["e1", "e2", "e2.0"], "assistant_person_unproven"),
        (["e1", "e2", "e1.0"], "assistant_template_unproven"),
    ],
)
def test_onboarding_requires_person_and_template_items_not_only_groups(evidence, reason):
    from core.errors import ApprovalError

    obs = observations()[:2]
    for index, kind in enumerate(["person", "template"]):
        obs[index]["items"] = [
            dict(ref=f"e{index + 1}.0", kind=kind, data={"person_id": "synthetic-person"})
        ]
    context = dict(business="onboarding", user={"facts": {}}, observations=obs)
    validator = Draft202012Validator(model_schema(context))
    raw = dict(intent="onboarding", candidate=dict(action="prepare_onboarding", evidence=evidence))
    assert not validator.is_valid(raw)
    with pytest.raises(ApprovalError) as exc:
        project(Decision.model_validate(raw), "onboarding", context["user"], obs)
    assert exc.value.detail == reason
    raw["candidate"]["evidence"] = ["e1", "e2", "e1.0", "e2.0"]
    assert validator.is_valid(raw)
    assert project(Decision.model_validate(raw), "onboarding", context["user"], obs)["candidate"]
