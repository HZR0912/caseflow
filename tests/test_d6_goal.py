from datetime import UTC, datetime

import pytest
from core.assistant.personnel_context import model_view
from core.assistant.personnel_goal import goal_kind, parse_time
from core.assistant.protocol import Decision, personnel_schema
from core.errors import ApprovalError
from jsonschema import Draft202012Validator


def test_relative_clock_is_server_anchored_in_shanghai():
    anchor = "2026-12-31T16:30:00+00:00"
    assert parse_time("明天09:00", "请在明天09:00结束", anchor) == "2027-01-02T01:00:00+00:00"
    assert parse_time("5分钟后", "立即生效，5分钟后回收", anchor) == "2026-12-31T16:35:00+00:00"
    assert parse_time("5分钟后到期", "立即生效，5分钟后到期", anchor) == "2026-12-31T16:35:00+00:00"
    assert (
        parse_time("2027-02-01 18:00", "至2027-02-01 18:00", anchor) == "2027-02-01T10:00:00+00:00"
    )
    assert datetime.fromisoformat(parse_time("现在", "现在办理", anchor)).tzinfo == UTC


@pytest.mark.parametrize("span", ["2026-11-08", "两三天", None])
def test_unproven_or_ambiguous_time_is_rejected(span):
    with pytest.raises(ApprovalError):
        parse_time(span, "临时权限两三天", "2026-11-08T00:00:00+00:00")


def test_goal_conflict_does_not_guess_new_identity_or_business():
    assert goal_kind("离职后再转岗") == {"offboarding", "role_change"}
    assert goal_kind("现在申请临时授权") == {"temporary_access"}


def test_small_model_schema_preserves_server_contract_and_rejects_foreign_business():
    validator = Draft202012Validator(personnel_schema())
    query = dict(intent="offboarding", queries=[dict(tool="people", query="Trusted emp")])
    validator.validate(query)
    Decision.model_validate(query)
    result = dict(
        intent="role_change",
        candidate=dict(action="prepare_role_change", evidence=["e1.0", "e2.0"]),
        personnel_goal=dict(
            operation="temporary_access",
            person="e1.0",
            context="e2.0",
            effective_text="现在",
            target_role_text="engineer",
            expires_text="5分钟后",
        ),
    )
    validator.validate(result)
    Decision.model_validate(result)
    for invalid in [
        {**query, "intent": "onboarding"},
        {**query, "queries": [dict(tool="catalog", query="tool")]},
        {**result, "personnel_goal": {**result["personnel_goal"], "person": "guessed-internal-id"}},
        {**query, "candidate": result["candidate"]},
    ]:
        assert list(validator.iter_errors(invalid))
    Draft202012Validator(personnel_schema(0)).validate(query)
    Draft202012Validator(personnel_schema(2)).validate(result)
    assert list(Draft202012Validator(personnel_schema(0)).iter_errors(result))
    assert list(Draft202012Validator(personnel_schema(2)).iter_errors(query))


def test_model_view_omits_binding_noise_without_changing_evidence_or_choices():
    from copy import deepcopy

    context = dict(
        observations=[
            dict(
                kind="personnel_context",
                ref="e2",
                complete=True,
                version_digest="bound-version",
                items=[
                    dict(
                        ref="e2.0",
                        data=dict(
                            snapshot_id="snapshot",
                            snapshot_version="snapshot-version",
                            blockers=[],
                            hr=dict(version=2, job_role="engineer"),
                            templates=[],
                            resources=[
                                dict(
                                    resource_index=7,
                                    resource_id="ticket:actual",
                                    version="ticket-version",
                                    requires_handover=True,
                                    facts=dict(project_id="source-project", unfinished=True),
                                    candidates=[
                                        dict(
                                            candidate_index=0,
                                            person_id="lead",
                                            account_id="lead-ticket",
                                            qualification_version="qualification-version",
                                        )
                                    ],
                                )
                            ],
                        ),
                    )
                ],
            )
        ]
    )
    before = deepcopy(context)
    view = model_view(context)
    assert context == before
    item = view["observations"][0]["items"][0]
    assert item["ref"] == "e2.0" and item["data"]["hr"]["version"] == 2
    resource = item["data"]["resources"][0]
    assert resource["resource_index"] == 7 and resource["requires_handover"]
    assert resource["candidates"] == [dict(candidate_index=0, person_id="lead")]
    assert "version" not in resource and "snapshot_id" not in item["data"]


def test_first_personnel_step_queries_before_claiming_ambiguity():
    decision = dict(intent="role_change", questions=["select_person"])
    assert list(Draft202012Validator(personnel_schema(0)).iter_errors(decision))
    Draft202012Validator(personnel_schema(1)).validate(decision)


def test_observed_personnel_blockers_allow_explanation_and_forbid_candidate():
    validator = Draft202012Validator(personnel_schema(2, blocked=True))
    validator.validate(dict(intent="offboarding", questions=["missing_evidence"]))
    assert list(
        validator.iter_errors(
            dict(
                intent="offboarding",
                candidate=dict(action="prepare_offboarding", evidence=["e1.0", "e2.0"]),
            )
        )
    )
    import json
    from types import SimpleNamespace

    from core.assistant.model import ConfiguredModel

    model = ConfiguredModel(
        SimpleNamespace(planning_providers=[SimpleNamespace(name="unit", model="no_network")])
    )
    context = dict(
        business="offboarding",
        observations=[
            dict(kind="person", items=[]),
            dict(
                kind="personnel_context",
                items=[dict(data=dict(blockers=["protected"], resources=[], hr={}, templates=[]))],
            ),
        ],
    )
    body, _ = model.envelope(context)
    system = body["messages"][0]["content"]
    visible = json.loads(system[system.index("{") :])
    assert visible == personnel_schema(2, blocked=True)


@pytest.mark.parametrize("business", ["offboarding", "role_change"])
def test_personnel_ambiguity_requires_actual_directory_observations(business):
    from core.assistant.reasoning import project

    decision = Decision.model_validate(dict(intent=business, questions=["select_person"]))
    user = dict(content="请查询 Trusted emp", facts={})
    with pytest.raises(ApprovalError, match="assistant_personnel_ambiguity_unproven"):
        project(decision, business, user, [])
    observation = dict(
        ref="e1",
        tool="people",
        complete=True,
        expires_at="2099-01-01T00:00:00+00:00",
        items=[dict(ref="e1.0", kind="person", data=dict(person_id="first"))],
    )
    with pytest.raises(ApprovalError, match="assistant_personnel_ambiguity_unproven"):
        project(decision, business, user, [observation])
    observation["items"].append(dict(ref="e1.1", kind="person", data=dict(person_id="second")))
    assert project(decision, business, user, [observation])["questions"]
