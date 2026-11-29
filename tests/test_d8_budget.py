"""D8 fees persist across failures, API/browser processes, and unlimited task calls."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from types import SimpleNamespace

import pytest
from core.errors import ApprovalError
from scripts.d8_budget import BUDGET_ID, BUDGET_USD, BudgetedModel, budget
from scripts.model_smoke_budget import SmokeBudget


@pytest.mark.parametrize("processes", [False, True])
def test_concurrent_fee_cap_atomic_restart_and_no_task_call_cap(tmp_path, monkeypatch, processes):
    path = tmp_path / "d8.json"
    monkeypatch.setattr("scripts.d8_budget.JOURNAL", path)
    budget().update(claim=True)

    def reserve(_):
        if processes:
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import sys; from core.errors import ApprovalError; "
                    "from scripts.model_smoke_budget import SmokeBudget; "
                    "from scripts.d8_budget import BUDGET_ID,BUDGET_USD; "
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
        assert sum(pool.map(reserve, range(51))) == 30
    saved = SmokeBudget(path, BUDGET_ID, BUDGET_USD, calls=None).update(claim=True)
    assert saved["calls"] == len(saved["reservations"]) == 30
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

    path = tmp_path / "d8.json"
    monkeypatch.setattr("scripts.d8_budget.JOURNAL", path)
    budget().update(claim=True)

    async def failed(self, context):
        raise error()

    monkeypatch.setattr(ConfiguredModel, "complete", failed)
    model = BudgetedModel(
        SimpleNamespace(planning_providers=[], assistant_round_usd=0.06, assistant_budget_usd=0.30)
    )
    monkeypatch.setattr(model, "reservation", lambda _: Decimal(".02"))
    for _ in range(2):
        with pytest.raises(error):
            await model.complete({})
    assert Decimal(budget().update()["reserved_usd"]) == Decimal(".04")
    attempts = [json.loads(p.read_text()) for p in path.with_suffix(".attempts").glob("*.json")]
    assert len(attempts) == 2 and all(r["status"] == "failed_reserved" for r in attempts)
