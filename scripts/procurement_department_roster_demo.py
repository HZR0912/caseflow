"""Run the roster browser check in a private, disposable company demo."""

import argparse
import asyncio
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts import procurement_chat_demo as demo

AREA = demo.ROOT / "tmp" / "procurement-department-roster"
HERE = Path(__file__).resolve()
BROWSER = HERE.with_name("procurement_department_roster_check.mjs")


async def test_department_roster_page(procurement, monkeypatch):
    directory = Path.cwd()
    if (
        directory != HERE.parents[2]
        or directory.parent.name != "procurement-department-roster"
        or not re.fullmatch(r"[a-f0-9]{32}", directory.name)
        or not (directory / "company").is_file()
    ):
        raise RuntimeError("Dedicated company fixture required")
    browser_exit = None

    async def run_browser(client, session, origin, codes, model):
        nonlocal browser_exit
        if session != directory:
            raise RuntimeError("Credential handoff is outside the isolated session")
        await demo.verify_company_logins(client, origin, codes)
        env = demo.isolated_env(directory)
        node = shutil.which("node", path=env.get("PATH"))
        if not node or model != demo.MODEL:
            raise RuntimeError("Browser prerequisites unavailable")
        body = {"origin": origin, "code": codes["manager_01"]}
        browser = directory.parents[2] / "scripts" / BROWSER.name
        result = await asyncio.to_thread(
            subprocess.run,
            [node, str(browser), str(directory / "browser.json")],
            input=json.dumps(body).encode(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            cwd=directory,
            timeout=180,
            check=False,
        )
        browser_exit = result.returncode
        (directory / "stop").touch()

    # Replace only private credential handoff; all page and business responses are real.
    monkeypatch.setattr(demo, "activate_company_logins", run_browser)
    await demo.test_interactive_chat(procurement)
    assert browser_exit == 0, "See the projected browser evidence"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", help="reuse source and assets from an earlier private run")
    args = parser.parse_args()
    if AREA.resolve() != AREA:
        raise SystemExit("Roster workspace must not be redirected")
    directory = AREA / uuid4().hex
    directory.mkdir(parents=True)
    demo.restrict_to_owner(directory)
    print(f"Roster evidence directory: {directory}", flush=True)
    (directory / "company").touch()
    dotenv = demo.ROOT / ".env"
    source = directory / "src"
    config = demo.model_env(dotenv)
    if args.baseline:
        if not re.fullmatch(r"[a-f0-9]{32}", args.baseline):
            parser.error("Expected an earlier private run ID")
        prior = AREA / args.baseline
        if (
            prior.resolve() != prior
            or prior == directory
            or not (prior / "runner.json").is_file()
            or any((prior / name).resolve() != prior / name for name in ("src", "dist"))
        ):
            parser.error("Baseline must be a completed run in this private workspace")
        shutil.copytree(
            prior / "src", source, ignore=shutil.ignore_patterns("node_modules", "__pycache__")
        )
        shutil.copytree(prior / "dist", directory / "dist")
        shutil.copyfile(HERE, source / "scripts" / HERE.name)
    else:
        demo.snapshot(directory, config)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.verify_integration",
            "-c",
            str(source / "pyproject.toml"),
            "-p",
            "tests.conftest",
            "-p",
            "tests.test_p0_p1_http_closure",
            "-p",
            "tests.test_p7_procurement_integration",
            "-p",
            "pytest_asyncio.plugin",
            "-p",
            "no:cacheprovider",
            "-q",
            "--tb=no",
            str(source / "scripts/procurement_department_roster_demo.py"),
        ],
        cwd=directory,
        env=demo.verifier_env(directory, dotenv),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    created = b"Isolated verification database created:" in result.stdout
    removed = b"Isolated verification database removed." in result.stdout
    (directory / "runner.json").write_text(
        json.dumps(
            {
                "exit_code": result.returncode,
                "db_created": created,
                "db_removed": removed,
                "browser_evidence": (directory / "browser.json").is_file(),
            }
        ),
        encoding="utf-8",
    )
    print(f"Verifier exit: {result.returncode}; isolated database removed: {removed}")
    return result.returncode or int(not (created and removed))


if __name__ == "__main__":
    raise SystemExit(main())
