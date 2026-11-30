import subprocess
import sys
from pathlib import Path

import pytest
from scripts import verify_procurement_batch2 as runner


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    git("init", "--quiet", "--template=")
    git("config", "core.autocrlf", "false")
    Path("windows.txt").write_bytes(b"first\r\nsecond\r\n")
    Path("with space.txt").write_bytes(b"first\nsecond\n")
    git("add", "--", "windows.txt", "with space.txt")
    return tmp_path


def git(*args):
    subprocess.run(["git", *args], check=True)


def create_nodes(root, name):
    suite = next(suite for suite in runner.BATCH2_SUITES if suite.name == name)
    for node in suite.nodes:
        path = root / node
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()


def test_eol_preserves_tracked_and_prints_scoped_stats(repo, capsys):
    (repo / "windows.txt").write_bytes(b"first\r\nupdated\r\n")
    (repo / "with space.txt").write_bytes(b"first\nupdated\n")
    assert runner.main(["--eol", "windows.txt", "with space.txt"]) == 0
    out = capsys.readouterr().out
    assert "windows.txt: i/crlf w/crlf" in out
    assert "with space.txt: i/lf w/lf" in out
    assert "git diff --stat" in out
    assert "git diff -w --stat" in out
    assert out.count("2 files changed, 2 insertions(+), 2 deletions(-)") == 2


@pytest.mark.parametrize(
    ("name", "content", "expected"),
    [
        ("windows.txt", b"first\nsecond\n", "i/crlf w/lf"),
        ("with space.txt", b"first\r\nsecond\r\n", "i/lf w/crlf"),
    ],
)
def test_eol_rejects_drift(repo, capsys, name, content, expected):
    (repo / name).write_bytes(content)
    assert runner.main(["--eol", name]) != 0
    assert f"EOL mismatch: {name}: {expected}" in capsys.readouterr().err


def test_untracked_only_does_not_check_unrelated_diff(repo, capsys):
    (repo / "untracked.txt").write_text("not indexed\n", encoding="utf-8")
    (repo / "with space.txt").write_bytes(b"unrelated trailing space \n")
    assert runner.main(["--eol", "untracked.txt"]) == 0
    out = capsys.readouterr().out
    assert "SKIP untracked: untracked.txt" in out
    assert "with space.txt" not in out


def test_diff_check_rejects_whitespace(repo, capsys):
    (repo / "with space.txt").write_bytes(b"trailing space \n")
    assert runner.main(["--eol", "with space.txt"]) != 0
    assert "with space.txt:1: trailing whitespace." in capsys.readouterr().err


def test_suite_definitions():
    assert [suite.name for suite in runner.BATCH2_SUITES] == [
        "t14-api",
        "t14-edge",
        "t15-api",
        "t15-edge",
        "t16-api",
        "t16-edge",
        "t17-api",
        "t17-edge",
        "batch1-browser",
        "batch1-workspace-rules",
        "d4",
        "t12-t13",
        "p7-procurement-replay",
        "p7-completion",
        "p7-operations",
        "p7-edges",
        "p8-continuation",
        "p8-paid-controls",
    ]
    assert [suite.name for suite in runner.BATCH2_SUITES if not suite.required] == [
        "p7-edges",
        "p8-continuation",
        "p8-paid-controls",
    ]
    for suite in runner.BATCH2_SUITES:
        command = suite.command()
        assert command == [
            sys.executable,
            "-m",
            "scripts.verify_integration",
            *suite.nodes,
            *suite.extra_args,
            "-q",
            "--tb=short",
        ]
        assert "--all-integration" not in command
        assert suite.extra_args == (("-s",) if suite.browser else ())
    assert [suite.name for suite in runner.BATCH2_SUITES if suite.browser] == [
        "t14-edge",
        "t15-edge",
        "t16-edge",
        "t17-edge",
        "batch1-browser",
    ]
    assert [suite.name for suite in runner.BATCH2_SUITES if suite.requires_no_dotenv] == [
        "t15-edge",
        "t16-edge",
        "t17-edge",
        "batch1-browser",
    ]
    expected_nodes = {
        "t15-api": ("tests/test_t15_allocation_unknown_verification_integration.py",),
        "t15-edge": ("tests/t15_allocation_unknown_browser.py",),
        "t16-api": ("tests/test_t16_manual_closure_integration.py",),
        "t16-edge": ("tests/t16_manual_closure_browser.py",),
        "t17-api": ("tests/test_t17_late_receipt_integration.py",),
        "t17-edge": ("tests/t17_late_receipt_browser.py",),
    }
    assert {
        suite.name: suite.nodes for suite in runner.BATCH2_SUITES if suite.name in expected_nodes
    } == expected_nodes


def test_suite_launch_forces_offline_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    create_nodes(tmp_path, "t14-api")
    monkeypatch.setenv("T14_SOURCE", "not inherited")
    monkeypatch.setenv("PLANNING_PROVIDERS", '["live"]')
    monkeypatch.setenv("ASSISTANT_MODEL_ENABLED", "true")
    calls = []

    def launch(command, *, cwd, env, check):
        calls.append((command, cwd, env, check))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(runner.subprocess, "run", launch)
    assert runner.main(["--suites", "--only", "t14-api"]) == 0
    [(command, cwd, env, check)] = calls
    assert command == runner.BATCH2_SUITES[0].command()
    assert cwd == tmp_path
    assert check is False
    assert "T14_SOURCE" not in env
    assert {key: env[key] for key in runner.OFFLINE_ENV} == {
        "PLANNING_PROVIDERS": "[]",
        "ASSISTANT_MODEL_ENABLED": "false",
        "ASSISTANT_BUDGET_USD": "0",
        "ASSISTANT_BUDGET_UNLIMITED": "false",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "",
        "LANGFUSE_PUBLIC_KEY": "",
        "LANGFUSE_SECRET_KEY": "",
        "ENV": "test",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
        "NO_PROXY": "127.0.0.1,localhost,::1",
    }


@pytest.fixture
def no_subprocess(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail(f"Unexpected subprocess: {args}")

    monkeypatch.setattr(runner.subprocess, "run", unexpected)


@pytest.mark.usefixtures("no_subprocess")
def test_list_and_dry_run(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    create_nodes(tmp_path, "t14-api")
    assert runner.main(["--list"]) == 0
    listing = capsys.readouterr().out
    assert all(suite.name in listing for suite in runner.BATCH2_SUITES)
    assert "present: tests/test_t14_paid_allocation_integration.py" in listing
    assert "missing: tests/test_p7_edges_integration.py" in listing
    assert (
        runner.main(["--suites", "--dry-run", "--only", "t14-api", "t14-edge", "--no-browser"]) == 0
    )
    out = capsys.readouterr().out
    assert "-m scripts.verify_integration tests/test_t14_paid_allocation_integration.py" in out
    assert "PLANNING_PROVIDERS='[]'" in out
    assert "ASSISTANT_MODEL_ENABLED='false'" in out
    assert "T14_SOURCE unset" in out
    assert "SKIP t14-edge: browser disabled" in out


@pytest.mark.usefixtures("no_subprocess")
@pytest.mark.parametrize("strict", [False, True])
def test_optional_missing(tmp_path, monkeypatch, capsys, strict):
    monkeypatch.chdir(tmp_path)
    args = ["--suites", "--only", "p7-edges"]
    if strict:
        args.append("--strict-optional")
    assert runner.main(args) == int(strict)
    captured = capsys.readouterr()
    expected = "p7-edges: missing tests/test_p7_edges_integration.py"
    assert expected in (captured.err if strict else captured.out)
    if not strict:
        assert "SKIP" in captured.out


@pytest.mark.usefixtures("no_subprocess")
def test_batch1_browser_dotenv_fails_before_launch(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    create_nodes(tmp_path, "t14-api")
    browser = tmp_path / "snapshot"
    create_nodes(browser, "batch1-browser")
    (browser / ".env").touch()
    args = ["--suites", "--only", "t14-api", "batch1-browser", "--batch1-browser-cwd", str(browser)]
    assert runner.main(args) != 0
    assert "batch1-browser: .env exists" in capsys.readouterr().err


@pytest.mark.usefixtures("no_subprocess")
@pytest.mark.parametrize("args", [[], ["--suites", "--only", "unknown-group"]])
def test_invalid_cli_exits_before_launch(capsys, args):
    with pytest.raises(SystemExit) as error:
        runner.main(args)
    assert error.value.code == 2
    assert "usage:" in capsys.readouterr().err
