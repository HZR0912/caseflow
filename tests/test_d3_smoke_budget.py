"""No real model calls: external ledger concurrency, crash and retry boundaries."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from types import SimpleNamespace

import pytest
from core.errors import ApprovalError
from scripts.model_smoke_budget import SmokeBudget


def test_concurrent_reservations_stop_at_call_cap(tmp_path):
    path = tmp_path / "budget.json"
    SmokeBudget(path, "test-d3-only", 0.12).update(claim=True)

    def reserve(_):
        try:
            SmokeBudget(path, "test-d3-only", 0.12).update(amount=".001")
            return True
        except ApprovalError:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(reserve, range(12))) == 6
    assert json.loads(path.read_text())["calls"] == 6


def test_fee_cap_and_configuration_are_immutable(tmp_path):
    path = tmp_path / "budget.json"
    budget = SmokeBudget(path, "test-d3-only", 0.01)
    budget.update(claim=True)
    budget.update(amount=".008")
    with pytest.raises(ApprovalError, match="exhausted"):
        budget.update(amount=".003")
    with pytest.raises(ApprovalError, match="configuration_changed"):
        SmokeBudget(path, "test-d3-only", 0.12).update(amount=0)
    assert json.loads(path.read_text())["calls"] == 1


def test_process_exit_preserves_claim_and_reservation(tmp_path):
    path = tmp_path / "budget.json"
    script = (
        "import os,sys; from scripts.model_smoke_budget import SmokeBudget; "
        "b=SmokeBudget(sys.argv[1],'test-d3-only',.12); "
        "b.update(claim=True); b.update(amount='.005'); os._exit(7)"
    )
    assert subprocess.run([sys.executable, "-c", script, str(path)]).returncode == 7
    with pytest.raises(ApprovalError, match="already_launched"):
        SmokeBudget(path, "test-d3-only", 0.12).update(claim=True)
    assert json.loads(path.read_text())["reserved_usd"] == "0.005"


@pytest.mark.parametrize("error", [TimeoutError, ConnectionError])
async def test_failed_network_attempt_remains_reserved(tmp_path, monkeypatch, error):
    from core.assistant.model import ConfiguredModel

    from tests.d3_model_smoke import BudgetedModel

    path = tmp_path / "budget.json"
    SmokeBudget(path, "test-d3-only", 0.12, calls=6).update(claim=True)
    monkeypatch.setenv("CASEFLOW_D3_CALL_JOURNAL", str(path))
    calls = []

    async def failed(self, context):
        calls.append(1)
        raise error()

    monkeypatch.setattr(ConfiguredModel, "complete", failed)
    model = BudgetedModel(
        SimpleNamespace(
            planning_providers=[], assistant_budget_id="test-d3-only", assistant_budget_usd=0.12
        )
    )
    monkeypatch.setattr(model, "reservation", lambda _: Decimal(".02"))
    for _ in range(6):
        with pytest.raises(error):
            await model.complete({})
    with pytest.raises(ApprovalError):
        await model.complete({})
    assert len(calls) == 6
    assert json.loads(path.read_text())["calls"] == 6


def test_two_processes_cannot_claim_same_batch(tmp_path):
    path = tmp_path / "budget.json"
    script = (
        "import sys; from scripts.model_smoke_budget import SmokeBudget; "
        "SmokeBudget(sys.argv[1],'test-d3-only',.12).update(claim=True)"
    )
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for _ in range(2)
    ]
    for process in processes:
        process.communicate(timeout=30)
    assert sorted(p.returncode for p in processes) == [0, 1]
