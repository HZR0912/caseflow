"""D6 fees persist across failures, API/browser processes, and unlimited task calls."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from types import SimpleNamespace

import pytest
from core.errors import ApprovalError
from scripts.d6_budget import BUDGET_ID, BUDGET_USD, BudgetedModel, budget
from scripts.model_smoke_budget import SmokeBudget


@pytest.mark.parametrize("processes", [False, True])
def test_concurrent_fee_cap_atomic_restart_and_no_task_call_cap(tmp_path, monkeypatch, processes):
    path = tmp_path / "d6.json"
    monkeypatch.setattr("scripts.d6_budget.JOURNAL", path)
    budget().update(claim=True)

    def reserve(_):
        if processes:
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import sys; from core.errors import ApprovalError; "
                    "from scripts.model_smoke_budget import SmokeBudget; "
                    "from scripts.d6_budget import BUDGET_ID,BUDGET_USD; "
                    "b=SmokeBudget(sys.argv[1],BUDGET_ID,BUDGET_USD,calls=None)\n"
                    "try: b.update(amount='.01')\nexcept ApprovalError: sys.exit(3)",
                    str(path),
                ],
                capture_output=True,
                timeout=30,
            )
            assert result.returncode in {0, 3}, result.stderr
            return result.returncode == 0
        try:
            budget().update(amount=".01")
            return True
        except ApprovalError:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(reserve, range(51))) == 45
    saved = SmokeBudget(path, BUDGET_ID, BUDGET_USD, calls=None).update(claim=True)
    assert saved["calls"] == len(saved["reservations"]) == 45
    assert Decimal(saved["reserved_usd"]) == BUDGET_USD
    with pytest.raises(ApprovalError, match="exhausted"):
        budget().update(amount=".00000001")
    with pytest.raises(ApprovalError, match="configuration_changed"):
        SmokeBudget(path, "d5-budget-must-not-be-used", ".30", calls=None).update()
    assert not path.with_suffix(".new").exists()


@pytest.mark.parametrize("error", [TimeoutError, ConnectionError])
async def test_failed_model_call_reservation_and_attempt_evidence_survive(
    tmp_path, monkeypatch, error
):
    from core.assistant.model import ConfiguredModel

    path = tmp_path / "d6.json"
    monkeypatch.setattr("scripts.d6_budget.JOURNAL", path)
    budget().update(claim=True)

    async def failed(self, context):
        raise error()

    monkeypatch.setattr(ConfiguredModel, "complete", failed)
    model = BudgetedModel(SimpleNamespace(planning_providers=[], assistant_round_usd=0.06))
    monkeypatch.setattr(model, "reservation", lambda _: Decimal(".02"))
    for _ in range(2):
        with pytest.raises(error):
            await model.complete({})
    assert Decimal(budget().update()["reserved_usd"]) == Decimal(".04")
    attempts = [json.loads(p.read_text()) for p in path.with_suffix(".attempts").glob("*.json")]
    assert len(attempts) == 2 and all(r["status"] == "failed_reserved" for r in attempts)


def test_approved_cap_increase_preserves_history_and_is_atomic_idempotent(tmp_path, monkeypatch):
    from scripts.d6_budget import apply_approved_cap_increase

    path = tmp_path / "original.json"
    monkeypatch.setattr("scripts.d6_budget.JOURNAL", path)
    old = SmokeBudget(path, BUDGET_ID, ".30", calls=None)
    old.update(claim=True)
    before = old.update(amount=".29489850")
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: apply_approved_cap_increase(), range(8)))
    after = budget().update()
    assert all(after[k] == v for k, v in before.items() if k != "cap_usd")
    assert Decimal(after["cap_usd"]) == BUDGET_USD
    assert len(after["cap_changes"]) == 1
    change = after["cap_changes"][0]
    assert change["from_usd"] == "0.30" and change["to_usd"] == "0.45"
    assert change["previous_sha256"] and change["authorization"]
    assert change["calls"] == 1 and change["reserved_usd"] == "0.29489850"
    with pytest.raises(ApprovalError, match="configuration_changed"):
        old.update(amount=".001")
    budget().update(amount=".15")
    assert Decimal(budget().update()["reserved_usd"]) == Decimal(".44489850")
    assert not path.with_suffix(".new").exists()


@pytest.mark.parametrize("cap", [None, ".24"])
def test_cap_increase_rejects_missing_or_unrecognized_history(tmp_path, monkeypatch, cap):
    from scripts.d6_budget import apply_approved_cap_increase

    path = tmp_path / "original.json"
    monkeypatch.setattr("scripts.d6_budget.JOURNAL", path)
    if cap is None:
        with pytest.raises(RuntimeError, match="ledger missing"):
            apply_approved_cap_increase()
        assert not path.exists()
    else:
        SmokeBudget(path, BUDGET_ID, cap, calls=None).update(claim=True)
        before = path.read_bytes()
        with pytest.raises(RuntimeError, match="Unrecognized D6 cap"):
            apply_approved_cap_increase()
        assert path.read_bytes() == before
