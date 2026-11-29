"""Acceptance manifest validation; no claim of service or model quality."""

from pathlib import Path

import pytest
from eval.scenarios import ServiceScenario, load_service_suite
from pydantic import ValidationError


def test_p9_matrix_is_complete_and_references_existing_tests():
    suite = load_service_suite(Path("eval/suites/p9_services.json"))
    expected = {
        f"{prefix}{number:02}"
        for prefix, count in (("A", 5), ("O", 6), ("R", 6), ("M", 8), ("S", 6), ("U", 2))
        for number in range(1, count + 1)
    }
    assert {case.id for case in suite.scenarios} == expected
    assert suite.model_quality_claim is False
    for case in suite.scenarios:
        for node in case.nodes:
            path, *test = node.split("::")
            source = Path(path).read_text(encoding="utf-8")
            if test:
                assert f"def {test[0]}(" in source, node


def test_service_manifest_rejects_external_commands_and_model_claims():
    with pytest.raises(ValidationError):
        ServiceScenario(id="A01", title="bad", nodes=["../outside.py"], invariants=["bound"])
    suite = load_service_suite(Path("eval/suites/p9_services.json")).model_dump()
    suite["model_quality_claim"] = True
    with pytest.raises(ValidationError):
        type(load_service_suite(Path("eval/suites/p9_services.json"))).model_validate(suite)


def test_matrix_does_not_turn_partial_or_skipped_evidence_into_success(tmp_path):
    from eval.scenarios import ServiceSuite
    from scripts.p9_report import summarize

    suite = ServiceSuite(
        version=2,
        name="evidence-negative",
        evidence_kind="real_service_integration",
        model_quality_claim=False,
        scenarios=[
            ServiceScenario(
                id="A01",
                title="two variants",
                nodes=["tests/test_example.py"],
                invariants=["both variants required"],
            )
        ],
    )
    collection = ["tests/test_example.py::test_case[one]", "tests/test_example.py::test_case[two]"]
    first = tmp_path / "first.xml"
    first.write_text(
        '<testsuite><testcase classname="tests.test_example" name="test_case[one]"/></testsuite>',
        encoding="utf-8",
    )
    assert not summarize(collection, [first], suite)["complete"]
    second = tmp_path / "second.xml"
    second.write_text(
        '<testsuite><testcase classname="tests.test_example" '
        'name="test_case[two]"><skipped/></testcase></testsuite>',
        encoding="utf-8",
    )
    assert not summarize(collection, [first, second], suite)["complete"]
    third = tmp_path / "third.xml"
    third.write_text(
        '<testsuite><testcase classname="tests.test_example" name="test_case[two]"/></testsuite>',
        encoding="utf-8",
    )
    assert summarize(collection, [first, second, third], suite)["complete"]
    assert not summarize(collection, [first, third, second], suite)["complete"]


async def test_model_probe_cannot_make_a_second_paid_call_or_use_fallback_as_raw_evidence():
    import httpx
    from eval.p9_model import OneCall

    sent = []

    def respond(request):
        sent.append(request)
        return httpx.Response(
            200,
            json={
                "model": "synthetic",
                "usage": {},
                "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        meter = OneCall(client)
        await meter.post(url="https://model.invalid", json={"model": "synthetic"})
        with pytest.raises(ValueError, match="one_live_call_limit"):
            await meter.post(url="https://model.invalid", json={"model": "synthetic"})
    assert len(sent) == 1
    assert meter.calls[0]["model_fields"]["start_date"] is None
