import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from scripts import verify_integration as runner

FILE = "tests/test_t12_revision_integration.py"


@pytest.mark.parametrize(
    "args", [[], ["tests", "-q"], ["-m", "integration"], ["--ignore", FILE], [FILE, "tests"]]
)
def test_wide_run_stops_before_database_setup(monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["verify_integration", *args])
    monkeypatch.setattr(runner, "get_settings", lambda: pytest.fail("unexpected database setup"))
    with pytest.raises(SystemExit, match=r"scripts\.verify_integration tests/.*\.py") as error:
        runner.main()
    assert error.value.code != 0


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ([FILE, "-q"], [FILE, "-q"]),
        (
            ["-m", "integration", FILE + "::test_revision_draft_masks_original_purpose"],
            ["-m", "integration", FILE + "::test_revision_draft_masks_original_purpose"],
        ),
        (["--all-integration", "-m", "integration", "-q"], ["-m", "integration", "-q"]),
        (["--all-integration"], ["-m", "integration", "-q"]),
    ],
)
def test_pytest_receives_selected_arguments(monkeypatch, args, expected):
    monkeypatch.setattr(sys, "argv", ["verify_integration", *args])
    monkeypatch.setattr(
        runner, "get_settings", lambda: SimpleNamespace(database_url="postgresql:///test")
    )
    monkeypatch.setattr(runner.psycopg, "connect", MagicMock())
    run = MagicMock()
    monkeypatch.setattr(runner.subprocess, "run", run)
    runner.main()
    assert run.call_args.args[0] == [sys.executable, "-m", "pytest", *expected]
