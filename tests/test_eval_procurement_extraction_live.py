"""Zero-cost tests of the opt-in Tier 2 transport and checkpoint protocol."""

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from apps.api.settings import PlanningProvider, Settings
from eval.gate import evaluate_procurement_extraction
from eval.run_procurement_extraction_eval import Event, GoldenCase, GoldenTurn
from eval.run_procurement_extraction_live import MeteredModel, main, run_live
from scripts.procurement_v2_live_budget import read_live_budget


class ModelStub:
    paid = False

    def __init__(self, *, broken=False):
        self.calls = []
        self.attempts = []
        self.broken = broken

    def readiness(self):
        return None

    async def complete(self, context):
        self.calls.append(context["utterance"])
        self.attempts.append({"stub": True})
        if self.broken is True or (
            isinstance(self.broken, str) and self.broken in context["utterance"]
        ):
            raise httpx.ReadTimeout("offline stub")
        return SimpleNamespace(
            content='{"schema_version":2,"ops":[{"op":"chitchat"}]}', finish_reason="stop"
        )

    def drain_attempts(self):
        attempts, self.attempts = self.attempts, []
        return attempts


@pytest.fixture
def cases():
    return [
        GoldenCase(
            id=case,
            turns=[
                GoldenTurn(
                    text=f"复杂测试输入{case}-{n}",
                    events=[Event(action="chitchat")],
                    forbidden=["request_quote"],
                )
                for n in range(count)
            ],
        )
        for case, count in (("TEST1", 1), ("TEST2", 2), ("TEST3", 1))
    ]


def test_paid_opt_in_mandatory(tmp_path, capsys):
    path = tmp_path / "report.json"
    with pytest.raises(SystemExit) as exc:
        main(["--output", str(path)])
    assert exc.value.code == 2
    assert "require --allow-paid-live" in capsys.readouterr().err
    assert not path.exists()


async def test_repeat_gates_and_resume_skip_completed_trials(tmp_path, cases):
    first, third = (tmp_path / f"r{n}.json" for n in (1, 3))
    model = ModelStub()
    r1 = await run_live(cases, model, None, repeats=1, output=first)
    assert len(model.calls) == 4
    assert r1["gate"]["passed"]
    assert not evaluate_procurement_extraction(r1, cases)["passed"]
    assert r1["metrics"]["pass@1"] == 1.0
    assert r1["metrics"]["pass^3"] is None and r1["metrics"]["pass^5"] is None
    assert r1["metrics"]["security_trials"] == 3

    model.calls.clear()
    r3 = await run_live(cases, model, None, repeats=3, output=third, resume_from=first)
    assert len(model.calls) == 8
    assert r3["trials"][:3] == r1["trials"]
    assert r3["transcripts"][:3] == r1["transcripts"]
    assert r3["gate"]["passed"]
    assert r3["metrics"]["pass^3"] == 1.0 and r3["metrics"]["pass^5"] is None
    assert r3["metrics"]["security_trials"] == 9
    assert all(score == 1.0 for score in r3["metrics"]["case_scores"].values())
    assert len(json.loads(third.read_bytes())["trials"]) == 9


async def test_two_consecutive_infra_errors_stop_mid_trial(tmp_path, cases):
    path = tmp_path / "stopped.json"
    model = ModelStub(broken=True)
    result = await run_live(cases, model, None, repeats=1, output=path)
    assert result["stop_reason"] == "consecutive-infra-errors"
    assert len(model.calls) == 2
    assert result["status"] == "stopped" and result["gate"] is None
    assert result["trials"][0]["turns"][0]["events"] == [{"action": "infra_error", "slots": {}}]
    assert result["partial_trial"]["turns"][0]["error_kind"] == "infra"
    assert result == json.loads(path.read_bytes())


async def test_infra_retry_preserves_archive_and_stops_on_first_recurrence(tmp_path, cases):
    archive, output = (tmp_path / f"{name}.json" for name in ("archive", "recovery"))
    stopped = await run_live(cases, ModelStub(broken="TEST2"), None, repeats=1, output=archive)
    assert stopped["stop_reason"] == "consecutive-infra-errors"
    assert len(stopped["trials"]) == 2
    original = archive.read_bytes()

    failing_model = ModelStub(broken="TEST2")
    failed_recovery = await run_live(
        cases,
        failing_model,
        None,
        repeats=1,
        output=output,
        resume_from=archive,
        retry_infra_errors=True,
    )
    assert failed_recovery["stop_reason"] == "infra-error-recurred-on-retry"
    assert len(failing_model.calls) == 1
    assert archive.read_bytes() == original
    assert failed_recovery["trials"] == stopped["trials"][:1]

    passing_model = ModelStub()
    recovered = await run_live(
        cases,
        passing_model,
        None,
        repeats=1,
        output=output,
        resume_from=archive,
        retry_infra_errors=True,
    )
    assert len(passing_model.calls) == 3
    assert recovered["infra_recovery"]["retried_trials"] == [{"case_id": "TEST2", "repeat": 1}]
    assert recovered["gate"]["passed"]
    assert recovered["metrics"]["infra_error_count"] == 0
    assert recovered["trials"][0] == stopped["trials"][0]
    assert archive.read_bytes() == original


async def test_configured_transport_reserves_before_send_and_never_saves_payload(tmp_path: Path):
    ledger = tmp_path / "budget.json"
    settings = Settings(
        _env_file=None,
        planning_providers=[
            PlanningProvider(
                name="fake",
                model="gpt-6.2-sol",
                base_url="https://offline.invalid",
                api_key="offline-secret",
                input_usd_per_million=0,
                output_usd_per_million=0,
            )
        ],
        assistant_model_enabled=True,
        assistant_budget_unlimited=True,
        assistant_budget_id="",
        assistant_budget_usd=0,
    )

    def respond(request):
        assert read_live_budget(ledger)["calls"] == 1
        assert json.loads(request.content)["response_format"] == {"type": "json_object"}
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {
                                    "schema_version": 2,
                                    "ops": [{"op": "chitchat", "reason": "offline-secret"}],
                                }
                            )
                        },
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        model = MeteredModel(settings, client, ledger)
        await model.complete({"utterance": "测试"})
        (evidence,) = model.drain_attempts()
    assert evidence["summary"]["ops"] == [{"op": "chitchat", "fields": ["reason"]}]
    assert "offline-secret" not in json.dumps(evidence)
