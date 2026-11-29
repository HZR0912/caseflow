"""Fee-capped D4 group: no call cap, but every reservation stays on the same ledger."""

import json
from decimal import Decimal
from types import SimpleNamespace

import pytest
from core.errors import ApprovalError
from scripts.d4_budget import BUDGET_ID, BUDGET_USD, BudgetedModel
from scripts.model_smoke_budget import SmokeBudget


def test_fee_capped_group_has_no_call_limit_but_stops_at_fee_cap(tmp_path):
    path = tmp_path / "budget.json"
    SmokeBudget(path, BUDGET_ID, BUDGET_USD, calls=None).update(claim=True)
    for accepted in range(1, 25):
        saved = SmokeBudget(path, BUDGET_ID, BUDGET_USD, calls=None).update(amount=".01")
        assert saved["calls"] == accepted
    with pytest.raises(ApprovalError, match="exhausted"):
        SmokeBudget(path, BUDGET_ID, BUDGET_USD, calls=None).update(amount=".01")
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["calls"] == 24 and Decimal(saved["reserved_usd"]) == Decimal("0.24")
    assert saved["max_calls"] is None


def test_fee_capped_group_resumes_without_resetting_reserved(tmp_path):
    path = tmp_path / "budget.json"
    first = SmokeBudget(path, BUDGET_ID, BUDGET_USD, calls=None)
    first.update(claim=True)
    first.update(amount=".008")
    second = SmokeBudget(path, BUDGET_ID, BUDGET_USD, calls=None)
    second.update(claim=True)  # restart of the same fee group is allowed
    second.update(amount=".008")
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["calls"] == 2
    assert Decimal(saved["reserved_usd"]) == Decimal("0.016")


def test_configuration_is_immutable_and_idless_reset_rejected(tmp_path):
    path = tmp_path / "budget.json"
    SmokeBudget(path, BUDGET_ID, BUDGET_USD, calls=None).update(claim=True)
    with pytest.raises(ApprovalError, match="configuration_changed"):
        SmokeBudget(path, BUDGET_ID, Decimal("0.5"), calls=None).update(amount=0)
    with pytest.raises(ApprovalError, match="configuration_changed"):
        SmokeBudget(path, "another-batch-id", BUDGET_USD, calls=None).update(amount=0)


@pytest.mark.parametrize("error", [TimeoutError, ConnectionError])
async def test_failed_request_remains_reserved(tmp_path, monkeypatch, error):
    from core.assistant.model import ConfiguredModel

    path = tmp_path / "budget.json"
    monkeypatch.setattr("scripts.d4_budget.JOURNAL", path)
    SmokeBudget(path, BUDGET_ID, BUDGET_USD, calls=None).update(claim=True)
    calls = []

    async def failed(self, context):
        calls.append(1)
        raise error()

    monkeypatch.setattr(ConfiguredModel, "complete", failed)
    model = BudgetedModel(
        SimpleNamespace(
            planning_providers=[],
            assistant_budget_id=BUDGET_ID,
            assistant_budget_usd=0.24,
        )
    )
    monkeypatch.setattr(model, "reservation", lambda _: Decimal(".02"))
    for _ in range(3):
        with pytest.raises(error):
            await model.complete({})
    assert len(calls) == 3
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["calls"] == 3 and Decimal(saved["reserved_usd"]) == Decimal("0.06")


def test_missing_cumulative_ledger_fails_closed(tmp_path, monkeypatch):
    from scripts.d4_budget import budget

    monkeypatch.setattr("scripts.d4_budget.JOURNAL", tmp_path / "missing.json")
    with pytest.raises(RuntimeError, match="reconcile history"):
        budget()


def test_output_directory_and_environment_cannot_reset_cumulative_ledger(tmp_path, monkeypatch):
    from scripts.d4_budget import budget

    path = tmp_path / "original.json"
    SmokeBudget(path, BUDGET_ID, BUDGET_USD, calls=None).update(claim=True)
    SmokeBudget(path, BUDGET_ID, BUDGET_USD, calls=None).update(amount=".1")
    monkeypatch.setattr("scripts.d4_budget.JOURNAL", path)
    monkeypatch.setenv("CASEFLOW_D4_CALL_JOURNAL", str(tmp_path / "replacement.json"))
    monkeypatch.chdir(tmp_path)
    assert budget().update(amount=".01")["reserved_usd"] == "0.11"
    assert not (tmp_path / "replacement.json").exists()


def test_concurrent_fee_reservations_are_atomic(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path / "budget.json"
    SmokeBudget(path, BUDGET_ID, BUDGET_USD, calls=None).update(claim=True)

    def reserve(_):
        try:
            SmokeBudget(path, BUDGET_ID, BUDGET_USD, calls=None).update(amount=".02")
            return True
        except ApprovalError:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(reserve, range(20))) == 12
    saved = json.loads(path.read_text())
    assert saved["calls"] == 12 and Decimal(saved["reserved_usd"]) == BUDGET_USD
    assert len(saved["reservations"]) == 12
