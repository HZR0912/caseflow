import json

import pytest
from core.errors import ApprovalError
from scripts import procurement_conversation_acceptance as acceptance
from scripts.procurement_formal_budget import journal, reserve


def test_v3_requires_a_full_new_bank():
    ids = acceptance.planned_ids("formal-v3", "model-enabled", [])
    assert ids == acceptance.CORE_IDS + [f"F{i:02}" for i in range(1, 13)]
    paths = acceptance.suite_paths("formal-v3")
    cases, hashes = acceptance.load_suite(paths)
    assert list(cases) == ids
    assert acceptance.load_suite(paths, hashes)[1] == hashes
    goals = {cases[i]["goal"] for i in ids[6:]}
    assert len(goals) == 12
    for tier in ("formal", "formal-v2"):
        old, _ = acceptance.load_suite(acceptance.suite_paths(tier))
        assert goals.isdisjoint(c.get("goal") for c in old.values())
    with pytest.raises(ValueError):
        acceptance.planned_ids("formal-v3", "rules-only", [])


def test_v3_call_cap_and_fee_cap_are_independent(tmp_path):
    for rate, limit in [("0.008", 90), ("0.06", 13)]:
        folder = tmp_path / rate
        folder.mkdir()
        path = folder / "formal-v3-budget.json"
        journal(path).update(claim=True)
        for _ in range(limit):
            reserve(path, rate)
        with pytest.raises(ApprovalError):
            reserve(path, rate)
        assert json.loads(path.read_bytes())["calls"] == limit
