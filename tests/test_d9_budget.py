"""D9 fees persist across failures, API/browser processes, and unlimited task calls."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from types import SimpleNamespace

import pytest
from core.errors import ApprovalError
from scripts.d9_budget import (
    BUDGET_ID,
    BUDGET_USD,
    BudgetedModel,
    apply_approved_cap_increase,
    budget,
)
from scripts.model_smoke_budget import SmokeBudget


@pytest.mark.parametrize("processes", [False, True])
def test_concurrent_fee_cap_atomic_restart_and_no_task_call_cap(tmp_path, monkeypatch, processes):
    path = tmp_path / "d9.json"
    monkeypatch.setattr("scripts.d9_budget.JOURNAL", path)
    budget().update(claim=True)

    def reserve(_):
        if processes:
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import sys; from core.errors import ApprovalError; "
                    "from scripts.model_smoke_budget import SmokeBudget; "
                    "from scripts.d9_budget import BUDGET_ID,BUDGET_USD; "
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
        assert sum(pool.map(reserve, range(120))) == 100
    saved = SmokeBudget(path, BUDGET_ID, BUDGET_USD, calls=None).update(claim=True)
    assert saved["calls"] == len(saved["reservations"]) == 100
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

    path = tmp_path / "d9.json"
    monkeypatch.setattr("scripts.d9_budget.JOURNAL", path)
    budget().update(claim=True)

    async def failed(self, context):
        raise error()

    monkeypatch.setattr(ConfiguredModel, "complete", failed)
    model = BudgetedModel(
        SimpleNamespace(planning_providers=[], assistant_round_usd=0.06, assistant_budget_usd=1.00)
    )
    monkeypatch.setattr(model, "reservation", lambda _: Decimal(".02"))
    for _ in range(2):
        with pytest.raises(error):
            await model.complete({})
    assert Decimal(budget().update()["reserved_usd"]) == Decimal(".04")
    attempts = [json.loads(p.read_text()) for p in path.with_suffix(".attempts").glob("*.json")]
    assert len(attempts) == 2 and all(r["status"] == "failed_reserved" for r in attempts)


def test_authorized_cap_increase_retains_history_once_and_restart_uses_new_cap(
    tmp_path, monkeypatch
):
    import hashlib

    path = tmp_path / "d9.json"
    monkeypatch.setattr("scripts.d9_budget.JOURNAL", path)
    old = SmokeBudget(path, BUDGET_ID, ".75", calls=None)
    old.update(claim=True)
    before = old.update(amount=".74237310")
    state = json.loads(path.read_text())
    state["cap_changes"] = [
        dict(from_usd="0.60", to_usd="0.75", authorization="prior-approved-addition")
    ]
    path.write_text(json.dumps(state), encoding="utf-8")
    raw = path.read_bytes()
    with ThreadPoolExecutor(max_workers=4) as pool:
        upgrades = list(pool.map(lambda _: apply_approved_cap_increase(), range(8)))
    after = upgrades[-1]
    assert all(u == after for u in upgrades)
    assert after["reservations"] == before["reservations"]
    assert after["calls"] == before["calls"] and after["reserved_usd"] == before["reserved_usd"]
    assert after["cap_usd"] == "1.00" and len(after["cap_changes"]) == 2
    assert after["cap_changes"][0] == state["cap_changes"][0]
    audit = after["cap_changes"][-1]
    assert audit["previous_sha256"] == hashlib.sha256(raw).hexdigest()
    assert audit["from_usd"] == "0.75" and audit["to_usd"] == "1.00"
    assert audit["calls"] == before["calls"]
    assert audit["reserved_usd"] == before["reserved_usd"]
    assert "user-20261109" in audit["authorization"]
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import scripts.d9_budget as d; d.JOURNAL=sys.argv[1]; "
            "assert d.BUDGET_USD==d.Decimal('1.00'); "
            "s=d.budget().update(amount='.25'); assert s['calls']==2; "
            "assert d.Decimal(s['reserved_usd'])==d.Decimal('.99237310')",
            str(path),
        ],
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    with pytest.raises(ApprovalError, match="exhausted"):
        budget().update(amount=".008")
    with pytest.raises(ApprovalError, match="configuration_changed"):
        old.update()
    assert not path.with_suffix(".new").exists()


@pytest.mark.parametrize("bad", ["missing", "identity", "cap", "history"])
def test_cap_increase_refuses_unrecognized_history(tmp_path, monkeypatch, bad):
    path = tmp_path / "d9.json"
    monkeypatch.setattr("scripts.d9_budget.JOURNAL", path)
    if bad != "missing":
        state = SmokeBudget(path, BUDGET_ID, ".75", calls=None).update(claim=True)
        if bad == "identity":
            state["budget_id"] = "other-stage"
        elif bad == "cap":
            state["cap_usd"] = ".90"
        else:
            state["reserved_usd"] = ".01"
        path.write_text(json.dumps(state), encoding="utf-8")
    raw = path.read_bytes() if path.exists() else None
    with pytest.raises(RuntimeError):
        apply_approved_cap_increase()
    assert (path.read_bytes() if path.exists() else None) == raw


def test_api_child_model_dependency_uses_approved_cap_and_original_round_limits(monkeypatch):
    import os

    env = {
        **os.environ,
        "ASSISTANT_MODEL_ENABLED": "true",
        "ASSISTANT_BUDGET_ID": BUDGET_ID,
        "ASSISTANT_BUDGET_USD": str(BUDGET_USD),
        "ASSISTANT_ROUND_USD": "0.06",
        "PLANNING_PROVIDERS": "[]",
    }
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from tests.d9_model_api_process import app,run_model; "
            "from scripts.d9_budget import BUDGET_ID,BUDGET_USD; "
            "from core.assistant.protocol import MAX_MODEL_CALLS,MAX_TOOL_CALLS,MAX_OUTPUT_TOKENS; "
            "m=app.dependency_overrides[run_model](); "
            "assert m.settings.assistant_budget_id==BUDGET_ID; "
            "assert m.settings.assistant_budget_usd==float(BUDGET_USD)==1.00; "
            "assert m.settings.assistant_round_usd==.06; "
            "assert (MAX_MODEL_CALLS,MAX_TOOL_CALLS,MAX_OUTPUT_TOKENS)==(3,6,900)",
        ],
        env=env,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
