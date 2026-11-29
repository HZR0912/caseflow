"""Regression for a natural procurement goal consuming its round on substring misses."""

import json
from types import SimpleNamespace

import pytest
from core.assistant.model import ConfiguredModel


def test_procurement_system_explains_literal_catalog_search_without_user_tool_instructions():
    model = ConfiguredModel(
        SimpleNamespace(
            planning_providers=[SimpleNamespace(name="no_network", model="envelope_only")]
        )
    )
    body, _ = model.envelope(
        dict(
            business="procurement",
            observations=[],
            user=dict(content="为我准备一席持续集成工具，用于研发构建。"),
        )
    )
    system = body["messages"][0]["content"]
    assert "目录是子串匹配" in system
    assert "空query" in system
    assert "查询步骤不输出facts" in system


@pytest.mark.parametrize("business", ["procurement", "onboarding"])
def test_unsaved_user_facts_are_excluded_from_model_schema(business):
    model = ConfiguredModel(
        SimpleNamespace(planning_providers=[SimpleNamespace(name="none", model="none")])
    )
    body, _ = model.envelope(dict(business=business, user={"facts": {}}, observations=[]))
    text = body["messages"][0]["content"]
    schema, _ = json.JSONDecoder().raw_decode(text[text.index("{") :])
    # Neither saved user facts nor observed handles are available in this context.
    assert schema["$defs"]["Fact"]["anyOf"] == [False]
    assert "personnel_goal" not in schema["properties"]
    if business == "onboarding":
        assert "procurement_goal" not in schema["properties"]
        assert schema["$defs"]["Candidate"]["properties"]["action"] == {
            "const": "prepare_onboarding"
        }


@pytest.mark.parametrize("business", ["onboarding", "offboarding", "role_change"])
def test_complete_empty_authorized_people_result_requires_missing_evidence(business):
    model = ConfiguredModel(
        SimpleNamespace(planning_providers=[SimpleNamespace(name="none", model="none")])
    )
    body, _ = model.envelope(
        dict(
            business=business,
            user={"facts": {}},
            observations=[dict(kind="person", items=[], complete=True)],
        )
    )
    assert 'questions:["missing_evidence"]' in body["messages"][0]["content"]


@pytest.mark.parametrize("business", ["procurement", "onboarding"])
def test_last_model_call_schema_disallows_a_fourth_step(business):
    model = ConfiguredModel(
        SimpleNamespace(planning_providers=[SimpleNamespace(name="none", model="none")])
    )
    body, _ = model.envelope(
        dict(
            business=business,
            user={"facts": {}},
            observations=[],
            limits={"remaining_model_calls": 1},
        )
    )
    text = body["messages"][0]["content"]
    schema, _ = json.JSONDecoder().raw_decode(text[text.index("{") :])
    assert schema["properties"]["queries"]["maxItems"] == 0
    assert len(schema["anyOf"]) == 1


@pytest.mark.parametrize("business", ["procurement", "onboarding"])
def test_initial_query_schema_cannot_offer_clarification_in_the_same_step(business):
    model = ConfiguredModel(
        SimpleNamespace(planning_providers=[SimpleNamespace(name="none", model="none")])
    )
    body, _ = model.envelope(
        dict(
            business=business,
            user={"facts": {}},
            observations=[],
            limits={"remaining_model_calls": 3},
        )
    )
    text = body["messages"][0]["content"]
    schema, _ = json.JSONDecoder().raw_decode(text[text.index("{") :])
    assert set(schema["properties"]) == {"intent", "queries"}
    assert schema["additionalProperties"] is False


def test_full_reuse_guidance_excludes_a_new_purchase_quote():
    model = ConfiguredModel(
        SimpleNamespace(planning_providers=[SimpleNamespace(name="none", model="none")])
    )
    body, _ = model.envelope(dict(business="procurement", observations=[], user={"facts": {}}))
    text = body["messages"][0]["content"]
    assert "许可覆盖全部数量时" in text
    assert "不带quote和quoted_total_cents" in text


@pytest.mark.parametrize("include_quote", [True, False])
def test_reused_license_and_new_purchase_quote_still_use_strict_original_validator(include_quote):
    from core.assistant.evidence import EvidenceError
    from core.assistant.reasoning import project

    from tests.test_d3_evidence_links import decision, observations

    obs = observations()
    obs[2]["items"] = [
        dict(
            ref="e3.0",
            kind="license",
            data=dict(
                item_id="ci-seat",
                order_id="synthetic-paid-order",
                available=2,
                department_id="front",
                valid_until=obs[2]["expires_at"],
            ),
        )
    ]
    obs[1]["query"]["quantity"] = 1
    obs[1]["items"][0]["data"].update(
        quantity=1,
        subtotal_cents=5500,
        total_cents=5540,
    )
    proposed = decision(
        "reuse_license",
        ["e1.0", "e3.0"] + (["e2.0"] if include_quote else []),
        lines=[
            dict(
                item="e1.0", quantity=1, licenses=["e3.0"], quote="e2.0" if include_quote else None
            )
        ],
    )
    if include_quote:
        with pytest.raises(EvidenceError) as error:
            project(proposed, "procurement", {"facts": {}}, obs)
        assert error.value.diagnostic["actual_relation"] == "quote_requirement_quantity_mismatch"
    else:
        output = project(proposed, "procurement", {"facts": {}}, obs)
        assert output["candidate"]["action"] == "reuse_license"
        assert output["candidate"]["lines"][0]["quote"] is None
        assert output["candidate"]["lines"][0]["licenses"][0]["available"] == 2
