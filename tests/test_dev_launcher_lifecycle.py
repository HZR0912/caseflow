import copy
import json
import sys
from pathlib import Path

import pytest
from scripts import procurement_conversation_acceptance as launcher
from scripts.procurement_conversation_dev_bank import (
    DEV_L_IDS,
    DEV_N_IDS,
    bank_digest,
    get_scenario,
)

# Synthetic compatibility evidence; independent of local acceptance runs.
ARCHIVE = Path(__file__).parent / "fixtures" / "procurement_canary"


@pytest.fixture
def l05_report():
    return json.loads((ARCHIVE / "L05.json").read_bytes())


def test_archived_l05_is_valid_without_rewriting_artifacts(l05_report):
    archive_file = ARCHIVE / "L05.json"
    before = archive_file.read_bytes()
    assert launcher.observed_canary("L05", l05_report["rounds"])
    assert launcher.evidence_verdicts(ARCHIVE, ["L05"]) == {"L05": "passed"}
    assert launcher.evidence_verdicts(ARCHIVE, ["L05"], formal=True) == {"L05": "invalid"}
    assert archive_file.read_bytes() == before


def _rounds(l05_report, ops):
    source = {turn["op"]: turn for turn in l05_report["rounds"]}
    rounds = []
    for op in ops:
        turn = copy.deepcopy(source.get(op, source["open"]))
        turn["op"] = op
        rounds.append(turn)
    return rounds


@pytest.mark.parametrize(
    ("case_id", "ops"),
    [
        ("L01", "open send teardown"),
        ("N09", "open send teardown"),
        ("L05", "open teardown"),
        ("L05", "open send"),
        ("L05", "open teardown send teardown"),
        ("L05", "open open send teardown"),
        ("L05", "send open teardown"),
        ("L05", "open switch-role send teardown"),
        ("L05", "open send reload teardown"),
        ("L02", "open switch-role send reload draft teardown"),
        ("L02", "open switch-role send send reload teardown"),
        ("L03", "open send send send draft reload teardown"),
        ("N01", "open send reload send send teardown"),
        ("N03", "open send send draft teardown"),
        ("N03", "open send send preview draft teardown"),
        ("N03", "open send send draft draft preview teardown"),
    ],
)
def test_invalid_canary_order(tmp_path, l05_report, case_id, ops):
    l05_report.update(case=case_id, rounds=_rounds(l05_report, ops.split()))
    _write(tmp_path / f"{case_id}.json", l05_report)
    assert not launcher.observed_canary(case_id, l05_report["rounds"])
    assert launcher.evidence_verdicts(tmp_path, [case_id]) == {case_id: "invalid"}


@pytest.mark.parametrize("op", ["open", "send", "teardown"])
def test_residual_status_zero_is_invalid_even_if_capability_counters_are_zero(l05_report, op):
    turn = next(turn for turn in l05_report["rounds"] if turn["op"] == op)
    turn["network"].append(dict(method="GET", path="/v1/workspace/capabilities", status=0))
    assert turn["capabilities"]["unexpected_status_zero"] == 0
    assert not launcher.observed_canary("L05", l05_report["rounds"])


def test_does_not_discard_proven_abort_counts_or_require_teardown_ui(l05_report):
    teardown = l05_report["rounds"][-1]
    teardown["capabilities"]["expected_aborts"] = 1
    teardown["ui"] = None
    assert launcher.observed_canary("L05", l05_report["rounds"])
    teardown["capabilities"]["unexpected_status_zero"] = 1
    assert not launcher.observed_canary("L05", l05_report["rounds"])


@pytest.mark.parametrize(
    ("case_id", "ops"),
    [
        ("L01", "open switch-role send teardown"),
        ("L02", "open switch-role send send send send send reload draft teardown"),
        ("L03", "open send send send reload teardown"),
        ("L03", "open send send send reload draft teardown"),
        ("N03", "open send send preview teardown"),
        ("N03", "open send send draft preview teardown"),
        ("N09", "open switch-role send teardown"),
    ],
)
def test_valid_case_specific_sequences(l05_report, case_id, ops):
    assert launcher.observed_canary(case_id, _rounds(l05_report, ops.split()))


def test_development_only_opt_in_and_formal_defaults():
    assert (*DEV_L_IDS, *DEV_N_IDS) == launcher.DEV_CANARY_IDS
    assert launcher.planned_ids("development", "model-enabled", ()) == ["D00", *launcher.CORE_IDS]
    assert launcher.planned_ids("development", "rules-only", ()) == launcher.CORE_IDS
    assert launcher.planned_ids("baseline", "rules-only", ()) == ["C01", "C06"]
    assert launcher.planned_ids("development", "model-enabled", DEV_L_IDS) == list(DEV_L_IDS)
    assert launcher.planned_ids("development", "model-enabled", DEV_N_IDS) == list(DEV_N_IDS)
    for tier, mode in [("baseline", "model-enabled"), ("development", "rules-only")]:
        with pytest.raises(ValueError, match="case-not-available-in-mode"):
            launcher.planned_ids(tier, mode, ["N01"])
    for tier, retained in launcher.FORMAL_IDS.items():
        assert launcher.planned_ids(tier, "model-enabled", ()) == launcher.CORE_IDS + retained
        with pytest.raises(ValueError, match="formal-requires-full-live-suite"):
            launcher.planned_ids(tier, "model-enabled", ["N01"])


def test_freeze_inputs_include_dev_registry_and_present_oracle(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    monkeypatch.setattr(launcher, "git", lambda *args: "")
    for name in (launcher.DEV_BANK_SOURCE, launcher.N_ORACLE_SOURCE):
        file = tmp_path / name
        file.parent.mkdir(exist_ok=True)
        file.write_text("example", encoding="utf-8")
    assert launcher.inputs({}).keys() == {launcher.DEV_BANK_SOURCE, launcher.N_ORACLE_SOURCE}


def _write(path, obj):
    path.write_text(json.dumps(obj), encoding="utf-8")


def _read(path):
    return json.loads(path.read_bytes())


def _freeze(output):
    path = output / "freeze.json"
    freeze = _read(path)
    freeze.update(
        manifest_sha256=launcher.sha(output / "build.json"),
        artifact_sha256=launcher._n_artifact_hashes(output, DEV_N_IDS),
    )
    _write(path, freeze)


def _package(output, l05_report, overrides=None):
    overrides = overrides or {}
    asset = output / "dist" / "index.html"
    asset.parent.mkdir()
    asset.write_text("<html></html>", encoding="utf-8")
    manifest = dict(
        head="a" * 40,
        mode="model-enabled",
        tier="development",
        suite_sha256={"core": "b" * 64},
        bank_sha256=bank_digest(),
        case_ids=list(DEV_N_IDS),
        files={name: "c" * 64 for name in launcher.N_REQUIRED_INPUTS},
        assets={"index.html": launcher.sha(asset)},
    )
    _write(output / "build.json", manifest)
    cases = {}
    batch = []
    calls = 0
    for case_id in DEV_N_IDS:
        scenario = get_scenario(case_id)
        status = overrides.get(case_id, "passed")
        if status == "missing":
            cases[case_id] = "missing"
            continue
        attribution, failure, scores = {
            "passed": (None, None, (True, True)),
            "failed": ("sut_failure", "canary-ui-parity", (True, False)),
            "early-failure": ("sut_failure", "canary-backend-state", (False, True)),
            "INVALID_TRIAL": (
                "simulator_error",
                "tester-invalid-scenario-input-purpose",
                (None, None),
            ),
            "infra_error": ("infra_error", "tester-provider-failed", (None, None)),
        }[status]
        backend, ui = scores
        sends = scenario.send_bounds[0] if backend is True else int(status == "early-failure")
        status = "failed" if status == "early-failure" else status
        ops = [*scenario.prefix_ops, *(["send"] * sends)]
        if backend is True:
            ops.extend(item.op for item in scenario.post_ops if not item.optional)
        rounds = _rounds(l05_report, [*ops, "teardown"])
        cases[case_id] = "passed" if status == "passed" else "failed"
        _write(
            output / f"{case_id}.json",
            dict(
                case=case_id,
                actor=scenario.actor,
                flow=scenario.flow,
                result=cases[case_id],
                failure=failure,
                rounds=rounds,
            ),
        )
        if status == "INVALID_TRIAL":
            _write(output / f"{case_id}-invalid-1.json", _read(output / f"{case_id}.json"))
        wire = [
            dict(
                round=number,
                attempt=1,
                http_status=200,
                exc_type=None,
                elapsed_ms=2,
                request_bytes=10,
                schema="json_schema",
                client_intent="cold",
            )
            for number in range(1, sends + 1)
        ]
        calls += len(wire)
        observations = dict(
            backend_state_ok=backend,
            ui_parity_ok=ui,
            provider_diag=None,
            capabilities={
                key: sum(turn["capabilities"][key] for turn in rounds)
                for key in ("responses", "expected_aborts", "unexpected_status_zero")
            },
        )
        _write(
            output / f"{case_id}-dev-1.json",
            dict(
                case=case_id,
                attempt=1,
                wire=wire,
                rounds=[],
                reload=None,
                preview=None,
                preflight={},
                **observations,
            ),
        )
        attempt = dict(
            attempt=1, status=status, attribution=attribution, failure=failure, **observations
        )
        assessment = dict(case=case_id, attempts=[attempt], **attempt)
        _write(output / f"{case_id}-assessment.json", assessment)
        batch.append(assessment)
    failures = any(status != "passed" for status in cases.values())
    _write(
        output / "assessment.json",
        dict(cases=batch, verdict="sut_failure" if failures else "passed"),
    )
    _write(
        output / "freeze.json",
        dict(
            unchanged=True,
            exit_code=int(failures),
            cases=cases,
            budget=dict(
                before=dict(calls=0, max_calls=80, reserved_usd="0", cap_usd="2.00"),
                after=dict(calls=calls + 8, max_calls=80, reserved_usd="0.32", cap_usd="2.00"),
            ),
        ),
    )
    _freeze(output)


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, (10, True, True, True)),
        ({"N01": "early-failure", "N02": "failed"}, (8, True, True, False)),
        ({"N01": "failed", "N02": "failed", "N03": "failed"}, (7, True, False, False)),
        ({"N01": "INVALID_TRIAL"}, (9, False, False, False)),
        ({"N01": "infra_error"}, (9, False, False, False)),
        ({"N01": "missing"}, (9, False, False, False)),
    ],
)
def test_summarize_n_fixed_denominator_and_completed_product_failure(
    tmp_path, l05_report, overrides, expected
):
    _package(tmp_path, l05_report, overrides)
    report = launcher.summarize_n(tmp_path)
    assert report["denominator"] == 10
    assert (
        tuple(report[key] for key in ("passed", "complete", "threshold_met", "launcher_green"))
        == expected
    )
    assert set(report["failures"]) == overrides.keys()
    assert report["wire"]["physical_calls"] > 0
    assert report["budget"]["reserved_calls"] == report["wire"]["physical_calls"] + 8
    if not overrides:
        assert report["wire"]["physical_calls"] == 19
    elif overrides.get("N01") == "early-failure":
        assert report["failures"] == {"N01": "sut_failure", "N02": "sut_failure"}
        assert report["cases"]["N01"]["backend_state_ok"] is False
        assert report["cases"]["N01"]["ui_parity_ok"] is True


def test_summarize_n_accounts_for_recovered_wire_without_penalizing_case(tmp_path, l05_report):
    _package(tmp_path, l05_report)
    path = tmp_path / "N09-dev-1.json"
    sidecar = _read(path)
    success = sidecar["wire"][0]
    transport_error = {**success, "http_status": None, "exc_type": "ReadError"}
    sidecar["wire"] = [transport_error, {**success, "attempt": 2}]
    _write(path, sidecar)
    _freeze(tmp_path)

    report = launcher.summarize_n(tmp_path)
    assert report["threshold_met"] and report["passed"] == 10
    assert report["wire"] == dict(
        physical_calls=20, recovered_rounds=1, transport_errors=1, http_errors=0
    )

    sidecar["wire"] = [success, {**transport_error, "attempt": 2}]
    _write(path, sidecar)
    _freeze(tmp_path)
    report = launcher.summarize_n(tmp_path)
    assert report["wire"]["recovered_rounds"] == 0
    assert report["cases"]["N09"]["status"] == "invalid"
    assert not report["threshold_met"]


@pytest.mark.parametrize(
    "mismatch", ["bank", "assets", "build", "artifact", "double-verdict", "unexpected-exit"]
)
def test_summarize_n_rejects_inconsistent_documents(tmp_path, l05_report, mismatch):
    _package(tmp_path, l05_report)
    build, freeze = (tmp_path / name for name in ("build.json", "freeze.json"))
    case_assessment = tmp_path / "N09-assessment.json"
    if mismatch in {"bank", "build"}:
        _write(build, {**_read(build), "bank_sha256": "0" * 64})
        if mismatch == "bank":
            _freeze(tmp_path)
    elif mismatch == "assets":
        (tmp_path / "dist" / "index.html").write_text("changed", encoding="utf-8")
    elif mismatch in {"artifact", "double-verdict"}:
        assessment = _read(case_assessment)
        assessment["ui_parity_ok"] = assessment["attempts"][0]["ui_parity_ok"] = False
        _write(case_assessment, assessment)
        if mismatch == "double-verdict":
            batch_file = tmp_path / "assessment.json"
            batch = _read(batch_file)
            batch["cases"][8] = assessment
            _write(batch_file, batch)
            sidecar = tmp_path / "N09-dev-1.json"
            _write(sidecar, {**_read(sidecar), "ui_parity_ok": False})
            _freeze(tmp_path)
    else:
        _write(freeze, {**_read(freeze), "exit_code": 2})
    report = launcher.summarize_n(tmp_path)
    assert not report["complete"]
    assert not report["threshold_met"]


def test_summarize_cli_is_read_only_and_does_not_enter_launcher(
    tmp_path, l05_report, monkeypatch, capsys
):
    _package(tmp_path, l05_report, {"N06": "failed", "N07": "failed"})
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    monkeypatch.setattr(launcher, "operating_env", lambda: pytest.fail("would launch services"))
    monkeypatch.setattr(sys, "argv", ["acceptance", "--summarize-n", str(tmp_path)])
    assert launcher.main() == 0
    summary = json.loads(capsys.readouterr().out)
    assert (summary["passed"], summary["denominator"], summary["launcher_green"]) == (8, 10, False)
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    (tmp_path / "N06.json").unlink()
    assert launcher.main() == 1
    assert json.loads(capsys.readouterr().out)["complete"] is False


@pytest.mark.parametrize(
    "args", [["--development"], ["--formal"], ["--case", "N01"], ["--rules-only"]]
)
def test_summarize_conflicts_with_launch_options(tmp_path, monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["acceptance", "--summarize-n", str(tmp_path), *args])
    with pytest.raises(SystemExit) as error:
        launcher.main()
    assert error.value.code == 2
