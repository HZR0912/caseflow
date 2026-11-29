"""D5 history survives the removal of the task call cap, failures and restarts."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from types import SimpleNamespace

import pytest
from core.errors import ApprovalError
from scripts.d5_budget import BUDGET_ID, BUDGET_USD, BudgetedModel, budget, reconcile_legacy
from scripts.model_smoke_budget import SmokeBudget


def test_approved_cap_increase_preserves_history_and_is_atomic_idempotent(tmp_path, monkeypatch):
    from scripts.d5_budget import apply_approved_cap_increase

    path = tmp_path / "original.json"
    monkeypatch.setattr("scripts.d5_budget.JOURNAL", path)
    old = SmokeBudget(path, BUDGET_ID, ".12", calls=None)
    old.update(claim=True)
    before = old.update(amount=".10801980")
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: apply_approved_cap_increase(), range(8)))
    after = budget().update()
    assert all(after[k] == v for k, v in before.items() if k != "cap_usd")
    assert Decimal(after["cap_usd"]) == Decimal(".30")
    assert len(after["cap_changes"]) == 1
    change = after["cap_changes"][0]
    assert change["from_usd"] == "0.12" and change["to_usd"] == "0.30"
    assert change["previous_sha256"] and change["authorization"]
    assert change["calls"] == 1 and change["reserved_usd"] == "0.10801980"
    with pytest.raises(ApprovalError, match="configuration_changed"):
        old.update(amount=".001")
    budget().update(amount=".18")
    assert Decimal(budget().update()["reserved_usd"]) == Decimal(".28801980")
    assert not path.with_suffix(".new").exists()


def test_cap_increase_rejects_unrecognized_history_without_writing(tmp_path, monkeypatch):
    from scripts.d5_budget import apply_approved_cap_increase

    path = tmp_path / "wrong.json"
    monkeypatch.setattr("scripts.d5_budget.JOURNAL", path)
    SmokeBudget(path, BUDGET_ID, ".18", calls=None).update(claim=True)
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="Unrecognized D5 cap"):
        apply_approved_cap_increase()
    assert path.read_bytes() == before


def test_legacy_reconciliation_is_idempotent_preserves_all_fees(tmp_path, monkeypatch):
    path = tmp_path / "original.json"
    path.write_text('{"calls":5,"reserved_usd":"0.01790100"}')
    monkeypatch.setattr("scripts.d5_budget.JOURNAL", path)
    reconcile_legacy()
    imported = json.loads(path.read_text())
    assert imported["calls"] == 5 and imported["reserved_usd"] == "0.01790100"
    assert imported["max_calls"] is None and imported["legacy_sha256"]
    assert imported["reservations"][0]["imported_calls"] == 5
    from scripts.d5_budget import apply_approved_cap_increase

    apply_approved_cap_increase()
    budget().update(claim=True)
    for _ in range(12):
        budget().update(amount=".001")
    reconcile_legacy()
    assert budget().update(claim=True)["calls"] == 17
    assert Decimal(budget().update()["reserved_usd"]) == Decimal(".02990100")


def test_unknown_history_and_missing_ledger_fail_closed(tmp_path, monkeypatch):
    path = tmp_path / "missing.json"
    monkeypatch.setattr("scripts.d5_budget.JOURNAL", path)
    with pytest.raises(RuntimeError, match="reconcile history"):
        budget()
    with pytest.raises(RuntimeError, match="reconcile history"):
        reconcile_legacy()
    path.write_text('{"calls":0,"reserved_usd":"0"}')
    with pytest.raises(RuntimeError, match="Unrecognized D5 history"):
        reconcile_legacy()


def test_no_task_call_cap_but_fees_and_identity_remain_bounded(tmp_path, monkeypatch):
    path = tmp_path / "budget.json"
    monkeypatch.setattr("scripts.d5_budget.JOURNAL", path)
    SmokeBudget(path, BUDGET_ID, BUDGET_USD, calls=None).update(claim=True)
    for _ in range(30):
        budget().update(amount=".01")
    assert budget().update(claim=True)["calls"] == 30
    with pytest.raises(ApprovalError, match="exhausted"):
        budget().update(amount=".00000001")
    for key, cap in [("another-id", BUDGET_USD), (BUDGET_ID, ".24")]:
        with pytest.raises(ApprovalError, match="configuration_changed"):
            SmokeBudget(path, key, cap, calls=None).update(amount=0)
    monkeypatch.setenv("CASEFLOW_D5_CALL_JOURNAL", str(tmp_path / "reset.json"))
    monkeypatch.chdir(tmp_path)
    assert Decimal(budget().update()["reserved_usd"]) == BUDGET_USD
    assert not (tmp_path / "reset.json").exists()


@pytest.mark.parametrize("error", [TimeoutError, ConnectionError])
async def test_failed_paid_request_keeps_reservation(tmp_path, monkeypatch, error):
    from core.assistant.model import ConfiguredModel

    path = tmp_path / "budget.json"
    monkeypatch.setattr("scripts.d5_budget.JOURNAL", path)
    SmokeBudget(path, BUDGET_ID, BUDGET_USD, calls=None).update(claim=True)

    async def failed(self, context):
        raise error()

    monkeypatch.setattr(ConfiguredModel, "complete", failed)
    model = BudgetedModel(SimpleNamespace(planning_providers=[]))
    monkeypatch.setattr(model, "reservation", lambda _: Decimal(".02"))
    for _ in range(3):
        with pytest.raises(error):
            await model.complete({})
    assert Decimal(budget().update()["reserved_usd"]) == Decimal(".06")
    attempts = list(path.with_suffix(".attempts").glob("*.json"))
    assert len(attempts) == 3
    assert all(json.loads(p.read_text())["status"] == "failed_reserved" for p in attempts)


@pytest.mark.parametrize("processes", [False, True])
def test_concurrent_reservations_are_atomic_across_threads_and_processes(tmp_path, processes):
    path = tmp_path / "budget.json"
    SmokeBudget(path, BUDGET_ID, BUDGET_USD, calls=None).update(claim=True)

    def reserve(_):
        if processes:
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import sys; from core.errors import ApprovalError; "
                    "from scripts.model_smoke_budget import SmokeBudget; "
                    "from scripts.d5_budget import BUDGET_ID,BUDGET_USD; "
                    "b=SmokeBudget(sys.argv[1],BUDGET_ID,BUDGET_USD,calls=None)\n"
                    "try: b.update(amount='.01')\n"
                    "except ApprovalError: sys.exit(3)",
                    str(path),
                ],
                capture_output=True,
                timeout=30,
            )
            assert result.returncode in {0, 3}, result.stderr
            return result.returncode == 0
        try:
            SmokeBudget(path, BUDGET_ID, BUDGET_USD, calls=None).update(amount=".01")
            return True
        except ApprovalError:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(reserve, range(38))) == 30
    saved = json.loads(path.read_text())
    assert saved["calls"] == len(saved["reservations"]) == 30
    assert Decimal(saved["reserved_usd"]) == BUDGET_USD
    assert not path.with_suffix(".new").exists()
