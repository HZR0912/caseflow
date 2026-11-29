"""Explicit synthetic observations for validator edge cases, zero model/network calls."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest
from core.assistant.evidence import EvidenceError
from core.assistant.protocol import Decision
from core.assistant.reasoning import project
from core.errors import ApprovalError


def observations():
    expires = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()

    def group(ref, tool, kind, data, query, complete=True):
        return {
            "ref": ref,
            "tool": tool,
            "complete": complete,
            "expires_at": expires,
            "query": query,
            "items": [{"ref": f"{ref}.{n}", "kind": kind, "data": d} for n, d in enumerate(data)],
        }

    products = [
        {"item_id": i, "currency": "CNY", "unit_price_cents": p}
        for i, p in [("ci-seat", 5500), ("design-seat", 12000)]
    ]
    return [
        group("e1", "catalog", "item", products, {"tool": "catalog"}),
        group(
            "e2",
            "quote",
            "quote",
            [
                {
                    "item_id": "ci-seat",
                    "quantity": 2,
                    "currency": "CNY",
                    "unit_price_cents": 5500,
                    "subtotal_cents": 11000,
                    "fees_cents": 20,
                    "tax_cents": 30,
                    "discount_cents": 10,
                    "total_cents": 11040,
                    "catalog_version": "v1",
                    "available_seats": 100,
                    "valid_until": expires,
                }
            ],
            {"tool": "quote", "ref": "e1.0", "quantity": 2},
        ),
        group("e3", "licenses", "license", [], {"tool": "licenses", "ref": "e1.0"}),
    ]


def decision(action="prepare_procurement", evidence=None, facts=None, lines=None):
    return Decision.model_validate(
        {
            "intent": "procurement",
            "facts": facts or [],
            "candidate": {
                "action": action,
                "evidence": evidence or ["e1.0", "e2.0"],
                "lines": lines or [],
            },
        }
    )


def test_valid_same_item_quantity_components_remain_usable():
    result = project(decision(), "procurement", {"facts": {"quantity": 2}}, observations())
    line = result["candidate"]["lines"][0]
    assert line["item_id"] == "ci-seat" and line["quantity"] == 2
    assert line["quote"]["total_cents"] == 11040
    assert result["candidate"]["executable"] is False


@pytest.mark.parametrize(
    "field,value",
    [
        ("item_id", "design-seat"),
        ("quantity", 1),
        ("currency", "USD"),
        ("catalog_version", ""),
        ("unit_price_cents", 5400),
        ("total_cents", 11000),
        ("subtotal_cents", 11001),
        ("available_seats", 1),
    ],
)
def test_quote_dimension_mismatch_is_rejected(field, value):
    obs = observations()
    obs[1]["items"][0]["data"][field] = value
    with pytest.raises(EvidenceError):
        project(decision(), "procurement", {"facts": {"quantity": 2}}, obs)


def test_empty_license_query_cannot_prove_other_product_absence():
    with pytest.raises(EvidenceError):
        project(
            decision("request_quote", ["e1.1", "e3"]), "procurement", {"facts": {}}, observations()
        )


def test_partial_license_is_explicit_and_wrong_scope_rejected():
    obs = observations()
    obs[2]["items"] = [
        {
            "ref": "e3.0",
            "kind": "license",
            "data": {
                "item_id": "ci-seat",
                "order_id": "synthetic-order",
                "available": 1,
                "department_id": "front",
                "valid_until": obs[2]["expires_at"],
            },
        }
    ]
    result = project(
        decision("reuse_license", ["e1.0", "e3.0"]), "procurement", {"facts": {"quantity": 2}}, obs
    )
    assert result["candidate"]["lines"][0]["coverage"] == "partial"
    with pytest.raises(EvidenceError):
        project(decision("reuse_license", ["e1.1", "e3.0"]), "procurement", {"facts": {}}, obs)


def test_multiple_items_require_explicit_lines():
    obs = observations()
    second = deepcopy(obs[1])
    second.update(ref="e4", query={"tool": "quote", "ref": "e1.1", "quantity": 2})
    second["items"][0]["ref"] = "e4.0"
    second["items"][0]["data"].update(
        item_id="design-seat", unit_price_cents=12000, subtotal_cents=24000, total_cents=24040
    )
    obs.append(second)
    with pytest.raises(EvidenceError):
        project(decision(evidence=["e2.0", "e4.0"]), "procurement", {"facts": {}}, obs)
    result = project(
        decision(
            evidence=["e2.0", "e4.0"],
            lines=[
                {"item": "e1.0", "quantity": 2, "quote": "e2.0"},
                {"item": "e1.1", "quantity": 2, "quote": "e4.0"},
            ],
        ),
        "procurement",
        {"facts": {}},
        obs,
    )
    assert len(result["candidate"]["lines"]) == 2


@pytest.mark.parametrize(
    "selected,accepted", [(None, False), ("legal-person", True), ("forged", False)]
)
def test_incomplete_people_need_current_legal_explicit_selection(selected, accepted):
    obs = observations()[0]
    obs.update(tool="people", complete=False, query={"tool": "people"})
    obs["items"] = [{"ref": "e1.0", "kind": "person", "data": {"person_id": "legal-person"}}]
    d = Decision.model_validate(
        {
            "intent": "offboarding",
            "facts": [{"field": "person", "source": "e1.0", "source_field": "person_id"}],
            "candidate": {"action": "prepare_offboarding", "evidence": ["e1.0"]},
        }
    )
    try:
        result = project(
            d, "offboarding", {"facts": {"selected_person_id": selected} if selected else {}}, [obs]
        )
    except ApprovalError:
        assert not accepted
    else:
        assert bool(result["candidate"]) == accepted


def test_safe_reference_diagnostic_no_original_values():
    obs = observations()[0]
    obs["items"] = [
        {
            "ref": "e1.0",
            "kind": "person",
            "data": {"person_id": "private-person-value", "employment_start": "2026-11-06"},
        }
    ]
    d = Decision.model_validate(
        {
            "intent": "onboarding",
            "questions": ["confirm_business_fields"],
            "facts": [{"field": "start_date", "source": "e1.0", "source_field": "start_date"}],
        }
    )
    with pytest.raises(EvidenceError) as error:
        project(d, "onboarding", {"facts": {}}, [obs])
    diagnostic = error.value.diagnostic
    assert diagnostic["path"] == "facts[0].source_field"
    assert diagnostic["expected_relation"] == "person/employment_start"
    assert diagnostic["schema_version"] == "d3-evidence-v2"
    assert "private-person-value" not in json.dumps(diagnostic)
    corrected = d.model_copy(deep=True)
    corrected.facts[0].source_field = "employment_start"
    result = project(corrected, "onboarding", {"facts": {}}, [obs])
    assert result["facts"][0]["value"] == "2026-11-06"


def test_targeted_complete_query_resolves_prior_partial_directory():
    obs = observations()[0]
    obs.update(tool="people", complete=False, query={"tool": "people"})
    obs["items"] = [{"ref": "e1.0", "kind": "person", "data": {"person_id": "first"}}]
    targeted = deepcopy(obs)
    targeted.update(ref="e2", complete=True, query={"tool": "people", "query": "unique-second"})
    targeted["items"] = [{"ref": "e2.0", "kind": "person", "data": {"person_id": "unique-second"}}]
    d = Decision.model_validate(
        {
            "intent": "offboarding",
            "facts": [{"field": "person", "source": "e2.0", "source_field": "person_id"}],
            "candidate": {"action": "prepare_offboarding", "evidence": ["e2.0"]},
        }
    )
    result = project(d, "offboarding", {"facts": {}}, [obs, targeted])
    assert result["candidate"]["action"] == "prepare_offboarding"


def test_onboarding_template_fact_cannot_belong_to_other_person():
    obs = observations()[0]
    obs.update(tool="people", query={"tool": "people"})
    obs["items"] = [{"ref": "e1.0", "kind": "person", "data": {"person_id": "first"}}]
    template = deepcopy(obs)
    template.update(ref="e2", tool="templates", query={"tool": "templates", "ref": "e1.0"})
    template["items"] = [
        {"ref": "e2.0", "kind": "template", "data": {"person_id": "other", "job_role": "engineer"}}
    ]
    d = Decision.model_validate(
        {
            "intent": "onboarding",
            "facts": [{"field": "target_role", "source": "e2.0", "source_field": "job_role"}],
            "candidate": {"action": "prepare_onboarding", "evidence": ["e1.0", "e2.0"]},
        }
    )
    with pytest.raises(ApprovalError):
        project(d, "onboarding", {"facts": {}}, [obs, template])


@pytest.mark.parametrize("department,quantity", [("back", 1), ("front", 2)])
def test_license_assignee_scope_and_count_must_match(department, quantity):
    obs = observations()
    obs[2]["items"] = [
        {
            "ref": "e3.0",
            "kind": "license",
            "data": {
                "item_id": "ci-seat",
                "order_id": "synthetic",
                "available": 2,
                "department_id": "front",
                "valid_until": obs[2]["expires_at"],
            },
        }
    ]
    people = deepcopy(obs[0])
    people.update(ref="e4", tool="people", query={"tool": "people"})
    people["items"] = [
        {
            "ref": "e4.0",
            "kind": "person",
            "data": {"person_id": "legal-person", "department_id": department},
        }
    ]
    obs.append(people)
    d = decision(
        "reuse_license",
        ["e1.0", "e3.0"],
        lines=[{"item": "e1.0", "quantity": quantity, "licenses": ["e3.0"], "people": ["e4.0"]}],
    )
    with pytest.raises(EvidenceError):
        project(d, "procurement", {"facts": {}}, obs)
