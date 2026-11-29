"""Synthetic protocol samples only; no historical response replay or paid requests."""

import json

import httpx
import pytest
from core.assistant.model import ConfiguredModel, Reply
from core.assistant.model_diagnostics import (
    ModelResponseError,
    protocol_diagnostic,
    response_metadata,
)
from core.assistant.protocol import Decision
from pydantic import ValidationError
from scripts.d3_smoke_evidence import artifact, save_artifact


@pytest.mark.parametrize(
    "provider,model,disable_thinking",
    [
        ("deepseek", "deepseek-flash", True),
        ("deepseek", "synthetic-other-model", False),
        ("explicit-double", "deepseek-flash", False),
    ],
)
async def test_flash_requests_bounded_json_without_default_thinking(
    provider, model, disable_thinking
):
    """Synthetic provider contract; not a replay of the historical paid response."""
    from apps.api.settings import Settings
    from core.assistant.protocol import MAX_OUTPUT_TOKENS

    settings = Settings(
        _env_file=None,
        planning_providers=[
            {
                "name": provider,
                "model": model,
                "base_url": "https://invalid.test/v1",
                "api_key": "synthetic-only",
            }
        ],
    )
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        assert body["max_tokens"] == MAX_OUTPUT_TOKENS == 900
        assert body["response_format"] == {"type": "json_object"}
        if disable_thinking:
            ready = body.get("thinking") == {"type": "disabled"}
        else:
            assert "thinking" not in body
            ready = True
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop" if ready else "length",
                        "message": {
                            "content": '{"intent":"procurement","questions":["quantity"]}'
                            if ready
                            else "",
                            "reasoning_content": "synthetic-private-reasoning-canary",
                        },
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 30 if ready else 900},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        reply = await ConfiguredModel(settings, client).complete({})
    assert len(calls) == 1
    assert Decision.model_validate_json(reply.content).intent == "procurement"
    assert reply.finish_reason == "stop"
    assert "canary" not in str(reply)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "synthetic-private-canary",
        '{"intent":',
        'prefix {"intent":"procurement","questions":["quantity"]}',
        '```json\n{"intent":"procurement","questions":["quantity"]}\n```',
        '{"intent":"procurement","questions":["quantity"]} trailing',
    ],
)
def test_invalid_json_is_rejected_without_excerpts(text):
    with pytest.raises(ValidationError) as error:
        Decision.model_validate_json(text)
    diagnostic = protocol_diagnostic(Reply(text, 1, 1, "length", 300), error.value)
    assert diagnostic["classification"] == "model_json_invalid"
    assert diagnostic["parse_position"]["offset"] >= 0
    assert diagnostic["parse_position"]["line"] >= 1
    assert diagnostic["finish_reason"] == "length"
    assert diagnostic["content_chars"] == len(text)
    assert diagnostic["response_bytes"] == 300
    assert "synthetic-private-canary" not in json.dumps(diagnostic)


def test_schema_failure_scrubs_field_names_and_values():
    content = json.dumps(
        {
            "intent": "procurement",
            "questions": ["quantity"],
            "synthetic-private-canary": "hidden-reasoning-canary",
        }
    )
    with pytest.raises(ValidationError) as error:
        Decision.model_validate_json(content)
    diagnostic = protocol_diagnostic(Reply(content), error.value)
    assert diagnostic["classification"] == "model_schema_invalid"
    assert diagnostic["path"] == ["unknown_field"]
    assert diagnostic["parse_position"] is None
    assert "canary" not in json.dumps(diagnostic)


@pytest.mark.parametrize(
    "reason,expected",
    [
        ("stop", "stop"),
        ("length", "length"),
        (None, "missing"),
        ("private-provider-canary", "unknown"),
        ({"secret": "canary"}, "unknown"),
    ],
)
def test_finish_reason_is_allowlisted(reason, expected):
    value = response_metadata("中", reason)
    assert value["finish_reason"] == expected
    assert value["content_chars"] == 1 and value["content_utf8_bytes"] == 3
    assert "canary" not in json.dumps(value)


@pytest.mark.parametrize(
    "data,classification",
    [
        (None, "provider_json_invalid"),
        ({"choices": []}, "provider_envelope_invalid"),
        ({"choices": [{"message": {"content": None}}]}, "model_content_invalid"),
        ({"choices": [{"message": {"content": "x" * 16001}}]}, "model_content_invalid"),
    ],
)
async def test_adapter_envelope_errors_have_safe_diagnostics(data, classification):
    from apps.api.settings import Settings

    settings = Settings(
        _env_file=None,
        planning_providers=[
            {
                "name": "explicit-double",
                "model": "synthetic",
                "base_url": "https://invalid.test/v1",
                "api_key": "synthetic-private-key-canary",
            }
        ],
    )

    def handler(request):
        assert json.loads(request.content)["response_format"] == {"type": "json_object"}
        return httpx.Response(
            200, content=b"invalid-json-canary" if data is None else json.dumps(data).encode()
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ModelResponseError) as error:
            await ConfiguredModel(settings, client).complete({})
    assert error.value.diagnostic["classification"] == classification
    assert "canary" not in json.dumps(error.value.diagnostic)


def test_success_and_failure_artifacts_survive_assertions_without_overwrite(tmp_path, capsys):
    for case, status in (("reuse", "completed"), ("empty", "waiting")):
        result = {
            "mode": "test_model",
            "status": status,
            "provider": "explicit-double",
            "model": "synthetic",
            "usage": {"model_calls": 3},
            "result": {
                "observations": [],
                "decision": None,
                "model_responses": [
                    {
                        "protocol": "validated",
                        "candidate_action": "request_quote",
                        "evidence": ["e2"],
                    }
                ],
            },
        }
        record = artifact(case, result, {"orders": []}, {"orders": []}, 0)
        record["sample_origin"] = "synthetic_unit_sample"
        assert record["model_next_step"] == {"action": "request_quote", "evidence": ["e2"]}
        assert record["server_verdict"]["decision_accepted"] is False
        save_artifact(record, tmp_path)
        assert json.loads((tmp_path / (case + ".json")).read_text())["business_snapshot_unchanged"]
        with pytest.raises(FileExistsError):
            save_artifact(record, tmp_path)
    assert capsys.readouterr().out.count('"sample_origin"') == 2


def test_runner_keeps_passing_stdout_and_batch_scoped_artifact_directory(tmp_path, monkeypatch):
    from apps.api.settings import Settings
    from scripts import d3_model_smoke

    settings = Settings(
        _env_file=None,
        planning_providers=[
            {
                "name": "explicit-double",
                "model": "synthetic",
                "base_url": "https://invalid.test/v1",
                "api_key": "synthetic-test-only",
                "input_usd_per_million": 1,
                "output_usd_per_million": 1,
            }
        ],
        assistant_model_enabled=True,
        assistant_budget_id="synthetic-runner-only",
        assistant_budget_usd=0.12,
        assistant_round_usd=0.06,
    )
    launches = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(d3_model_smoke, "get_settings", lambda: settings)
    monkeypatch.setattr(d3_model_smoke.sys, "argv", ["d3_model_smoke", "--approved"])
    monkeypatch.setattr(
        d3_model_smoke.subprocess,
        "run",
        lambda command, **kwargs: launches.append((command, kwargs)),
    )
    d3_model_smoke.main()
    command, options = launches[0]
    assert "-s" in command and "--tb=short" in command
    assert "scripts.verify_integration" in command
    assert options["env"]["CASEFLOW_D3_EVIDENCE_DIR"].endswith(".evidence")
    assert options["env"]["CASEFLOW_D3_CALL_JOURNAL"].endswith(".json")
