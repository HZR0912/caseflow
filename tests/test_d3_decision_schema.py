"""Published model schema must enforce the same step boundaries as the server."""

import json

import pytest
from core.assistant.model import Reply
from core.assistant.model_diagnostics import protocol_diagnostic
from core.assistant.protocol import Decision
from jsonschema import Draft202012Validator
from pydantic import ValidationError

QUERY = [{"tool": "catalog", "query": "ci-seat"}]
CANDIDATE = {"action": "request_quote", "evidence": ["e1"]}
FACTS = [{"field": "quantity", "source": "user", "source_field": "quantity"}]
GOAL = {"quantity_text": "two", "purpose_text": "design", "items": ["e1.0"]}


@pytest.mark.parametrize(
    "fields,valid",
    [
        ({"queries": QUERY}, True),
        ({"queries": QUERY, "candidate": None, "facts": [], "questions": []}, True),
        ({"queries": QUERY, "candidate": CANDIDATE}, False),
        ({"queries": QUERY, "facts": FACTS}, False),
        ({"queries": QUERY, "questions": ["quantity"]}, False),
        ({"queries": QUERY, "procurement_goal": GOAL}, False),
        ({}, False),
        ({"queries": [], "candidate": None, "questions": []}, False),
        ({"facts": FACTS}, False),
        ({"procurement_goal": GOAL}, False),
        ({"candidate": CANDIDATE}, True),
        ({"questions": ["quantity"]}, True),
        ({"queries": [], "candidate": CANDIDATE, "facts": FACTS}, True),
        ({"questions": ["quantity"], "procurement_goal": GOAL}, True),
    ],
)
def test_published_schema_matches_server_step_boundaries(fields, valid):
    data = {"intent": "procurement", **fields}
    schema = Decision.model_json_schema()
    Draft202012Validator.check_schema(schema)
    assert Draft202012Validator(schema).is_valid(data) is valid
    if valid:
        Decision.model_validate(data)
    else:
        with pytest.raises(ValidationError):
            Decision.model_validate(data)


@pytest.mark.parametrize(
    "fields,rule",
    [
        (
            {"queries": QUERY, "candidate": CANDIDATE},
            "query_step_cannot_claim_unobserved_conclusions",
        ),
        ({"facts": FACTS}, "next_step_required"),
    ],
)
def test_step_rejection_names_only_controlled_rule(fields, rule):
    reply = Reply(json.dumps({"intent": "procurement", **fields}))
    with pytest.raises(ValidationError) as caught:
        Decision.model_validate_json(reply.content)
    diagnostic = protocol_diagnostic(reply, caught.value)
    assert diagnostic["rule"] == rule
    assert "ci-seat" not in json.dumps(diagnostic)


def test_unrecognized_validation_context_does_not_leak_exception_text():
    class SyntheticError:
        def errors(self, **kwargs):
            return [
                {"loc": (), "type": "value_error", "ctx": {"error": ValueError("private-canary")}}
            ]

    diagnostic = protocol_diagnostic(Reply("{}"), SyntheticError())
    assert diagnostic.get("rule") is None
    assert "canary" not in json.dumps(diagnostic)
