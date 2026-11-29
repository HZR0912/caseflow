"""评测看板端点：只返回摘要、过滤杂项、按配置去重、授权走 OPA。"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from apps.api.main import app
from apps.api.settings import get_settings
from fastapi.testclient import TestClient

pytestmark = pytest.mark.usefixtures("unit_identity_directory")

TOKEN = "eval-test-token"
evals_module = sys.modules["apps.api.evals"]


def credential(token: str, role: str = "admin") -> dict:
    return {
        "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
        "user_id": "u_eval",
        "role": role,
        "tenant": "acme",
    }


class FakePolicy:
    def __init__(self, allow=True):
        self.allow = allow

    async def authorize(self, query):
        return SimpleNamespace(
            allow=self.allow,
            reason="allowed_by_role" if self.allow else "role_not_permitted",
            degraded=False,
        )


def run_file(path: Path, *, passed: bool, started: str, profile="rules-v1", run_id="r1"):
    path.write_text(
        json.dumps(
            {
                "protocol": "v1",
                "profile": profile,
                "repeats": 5,
                "run_id": run_id,
                "started_at": started,
                "trials": [{"scenario_id": "x", "passed": passed}] * 600,
                "gate": {
                    "passed": passed,
                    "checks": {"pass5_gt_075": passed},
                    "metrics": {"trials": 600, "passed": 600 if passed else 500, "pass5": 1.0},
                },
            }
        ),
        encoding="utf-8",
    )


@pytest.fixture
def client(monkeypatch, tmp_path):
    runs, baselines = tmp_path / "results", tmp_path / "baselines"
    runs.mkdir()
    baselines.mkdir()
    run_file(runs / "older-ok.json", passed=True, started="2026-01-01T00:00:00+00:00")
    run_file(runs / "newer-ok.json", passed=True, started="2026-02-01T00:00:00+00:00")
    run_file(runs / "newer-fail.json", passed=False, started="2026-03-01T00:00:00+00:00")
    # 杂项：列表形态的探针文件必须被忽略
    (runs / "probe.json").write_text("[1,2,3]", encoding="utf-8")
    (runs / "notes.json").write_text(
        json.dumps({"summary": {"trials": 20}, "provenance": "manual"}), encoding="utf-8"
    )
    run_file(baselines / "base.json", passed=True, started="2025-12-01T00:00:00+00:00")
    monkeypatch.setattr(evals_module, "RUNS", runs)
    monkeypatch.setattr(evals_module, "BASELINES", baselines)
    evals_module._cache.cache_clear()

    monkeypatch.setenv("AUTH_CREDENTIALS", json.dumps([credential(TOKEN)]))
    get_settings.cache_clear()
    with TestClient(app) as test_client:
        # lifespan 启动时会重建 state.policy，替身要装在启动之后。
        real_policy = app.state.policy
        app.state.policy = FakePolicy()
        try:
            yield test_client
        finally:
            app.state.policy = real_policy
    get_settings.cache_clear()
    evals_module._cache.cache_clear()


def get(client):
    return client.get("/v1/eval/summary", headers={"Authorization": "Bearer " + TOKEN})


def test_returns_summary_runs_without_trial_details(client):
    response = get(client)
    assert response.status_code == 200
    body = response.json()
    names = [run["file"] for run in body["runs"]]
    # 最新一条通过 + 最新一条失败；更早的同配置通过被去重
    assert names == ["newer-fail.json", "newer-ok.json"]
    assert [b["file"] for b in body["baselines"]] == ["base.json"]
    assert "trials" in body["runs"][0]["gate"]["metrics"]
    assert all("trials" not in run for run in body["runs"])


def test_ignores_non_run_json(client):
    body = get(client).json()
    assert "probe.json" not in [run["file"] for run in body["runs"]]
    assert "notes.json" not in [run["file"] for run in body["runs"]]


def test_failed_gate_lists_failed_checks(client):
    body = get(client).json()
    failed = body["runs"][0]
    assert failed["gate"]["passed"] is False
    assert failed["gate"]["failed"] == ["pass5_gt_075"]


def test_requires_eval_read_permission(client):
    app.state.policy = FakePolicy(allow=False)
    response = get(client)
    assert response.status_code == 403
    assert response.json()["detail"]["reason"] == "role_not_permitted"
