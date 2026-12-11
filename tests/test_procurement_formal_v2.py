import json
from decimal import Decimal
from types import SimpleNamespace

import pytest
from apps.api import settings
from core.assistant.model import ConfiguredModel
from core.errors import ApprovalError
from scripts import procurement_conversation_acceptance as acceptance
from scripts import procurement_conversation_acceptance_tester as tester
from scripts.procurement_formal_budget import guard_product, journal, reserve

from tests.formal_suite_fixture import suite_paths_with_synthetic_core


def test_v2_settings_load_without_export_and_redact_errors(monkeypatch):
    monkeypatch.delenv("PLANNING_PROVIDERS", raising=False)
    candidate = SimpleNamespace(
        model="gpt-6.2-sol",
        base_url="https://example.invalid",
        api_key=SimpleNamespace(get_secret_value=lambda: "synthetic"),
    )
    paths = []

    def configured(*, _env_file):
        paths.append(_env_file)
        return SimpleNamespace(planning_providers=[candidate])

    monkeypatch.setattr(settings, "Settings", configured)
    assert acceptance.formal_v2_provider() is candidate
    assert paths == [acceptance.ROOT / ".env"]

    def invalid(**kwargs):
        raise ValueError("synthetic-secret")

    monkeypatch.setattr(settings, "Settings", invalid)
    with pytest.raises(SystemExit) as exc:
        acceptance.formal_v2_provider()
    assert str(exc.value) == "invalid PLANNING_PROVIDERS configuration"
    assert exc.value.__suppress_context__


def test_second_bank_has_its_own_frozen_goals_and_requires_all_core_cases(tmp_path):
    ids = acceptance.planned_ids("formal-v2", "model-enabled", [])
    paths = suite_paths_with_synthetic_core("formal-v2", tmp_path)
    cases, hashes = acceptance.load_suite(paths)
    assert set(cases) == set(ids) and len(ids) == 18
    assert not set(acceptance.RETAINED_IDS).intersection(ids)
    assert len({cases[i]["goal"] for i in acceptance.V2_IDS}) == 12
    assert set(paths) == {"core", "retained_v2"}
    assert acceptance.load_suite(paths, hashes)[1] == hashes
    statuses = dict.fromkeys(ids, "passed")

    def verdict():
        return acceptance.resolve_formal(
            statuses, unchanged=True, exit_code=0, retained_ids=acceptance.V2_IDS
        )["verdict"]

    statuses["E01"] = "soft-failure"
    assert verdict() == "passed"
    statuses["E02"] = "soft-failure"
    assert verdict() == "failed-threshold"
    statuses["E02"] = "hard-failure"
    assert verdict() == "failed-hard"


async def test_product_and_tester_share_last_call_before_either_sends(tmp_path, monkeypatch):
    path = tmp_path / "budget.json"
    journal(path).update(claim=True)
    for _ in range(59):
        reserve(path, 0)

    async def sent(self, context):
        return "sent"

    monkeypatch.setattr(ConfiguredModel, "complete", sent)
    guard_product(path)
    assert await ConfiguredModel.complete(SimpleNamespace(reservation=lambda _: 0), {}) == "sent"
    monkeypatch.setenv("CASEFLOW_FORMAL_BUDGET", str(path))
    provider = SimpleNamespace(
        model="gpt-6.2-sol",
        base_url="https://example.invalid",
        api_key=SimpleNamespace(get_secret_value=lambda: "synthetic"),
        timeout_s=5,
        input_usd_per_million=0,
        output_usd_per_million=0,
    )
    with pytest.raises(ApprovalError):
        await tester.next_message(provider, "准备草稿", [], [])
    saved = json.loads(path.read_bytes())
    assert saved["calls"] == 60 and Decimal(saved["reserved_usd"]) == Decimal("0.480")


def test_fee_cap_fails_closed_after_reopening_journal(tmp_path):
    path = tmp_path / "budget.json"
    journal(path).update(claim=True)
    for _ in range(8):
        reserve(path, "0.06")
    with pytest.raises(ApprovalError):
        reserve(path, "0.03")
    with pytest.raises(ApprovalError):
        journal(path).update(claim=True)
    assert json.loads(path.read_bytes())["calls"] == 8
