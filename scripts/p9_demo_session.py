"""Start/status/stop a local rehearsal via the existing disposable DB verifier."""

import argparse
import json
import os
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
POINTER = ROOT / "tmp/p9-demo-active.json"


def supervisor_running(current):
    if not current:
        return False
    pid = int(current["verifier_pid"])
    if os.name == "nt":
        result = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                f"Get-Process -Id {pid} -ErrorAction SilentlyContinue | "
                "Select-Object -ExpandProperty ProcessName",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return result.stdout.strip().lower() in {"python", "pythonw", "python3"}
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def api_reachable(ready):
    if not ready or ready["status"] != "ready":
        return False
    url = ready["url"].split("/approvals")[0] + "/readyz"
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            return response.status == 200
    except (urllib.error.URLError, TimeoutError):
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "status", "stop"))
    parser.add_argument(
        "--no-model",
        action="store_true",
        help="start with the assistant model off (rule/structured fallback, no paid calls)",
    )
    args = parser.parse_args()
    current = json.loads(POINTER.read_text(encoding="utf-8")) if POINTER.exists() else None
    ready_path = Path(current["directory"]) / "ready.json" if current else None
    ready = (
        json.loads(ready_path.read_text(encoding="utf-8"))
        if ready_path and ready_path.exists()
        else None
    )
    running = supervisor_running(current)
    if args.action == "status":
        print(
            json.dumps(
                {
                    "session": current,
                    "readiness": ready,
                    "supervisor_running": running,
                    "api_reachable": api_reachable(ready),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    if args.action == "stop":
        if not current:
            parser.error("No rehearsal session has been created")
        (Path(current["directory"]) / "stop").touch()
        print("Stop requested; verifier will close this session and remove its own database.")
        return
    if running:
        parser.error("Existing session may still be running; inspect status and stop it first")
    for port in (15432, 16379):
        with socket.create_connection(("127.0.0.1", port), timeout=3):
            pass
    if not (ROOT / "apps/web/dist/index.html").exists():
        parser.error("Build apps/web first")
    directory = ROOT / "tmp" / ("p9-live-demo-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
    directory.mkdir(parents=True, exist_ok=False)
    env = {
        **os.environ,
        "DATABASE_URL": "postgresql://caseflow_verify:isolated_verify_only@127.0.0.1:15432/postgres",
        "REDIS_URL": "redis://127.0.0.1:16379/0",
        "PYTHONUTF8": "1",
        "CASEFLOW_DEMO_DIRECTORY": str(directory),
        # The session reads the assistant model configuration from .env unless told not to.
        # The rehearsal still runs against the disposable database and MockCorp only.
        "CASEFLOW_DEMO_MODEL": "off" if args.no_model else "configured",
    }
    if args.no_model:
        env["PLANNING_PROVIDERS"] = "[]"
        env["ASSISTANT_MODEL_ENABLED"] = "false"
    if os.name == "nt":
        opa_path = Path(os.environ["LOCALAPPDATA"]) / "Programs/opa"
        env["PATH"] = str(opa_path) + os.pathsep + env["PATH"]
    command = [
        sys.executable,
        "-m",
        "scripts.verify_integration",
        "tests/p9_demo_session.py",
        "-s",
        "-v",
        "--tb=short",
        f"--junitxml={directory / 'session.xml'}",
    ]
    with (directory / "session.log").open("wb") as log:
        process = subprocess.Popen(
            command,
            cwd=ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    current = {"directory": str(directory), "verifier_pid": process.pid}
    POINTER.write_text(json.dumps(current, indent=2), encoding="utf-8")
    print(json.dumps(current, indent=2))
    print("Starting; run python -m scripts.p9_demo_session status for the ready URL.")


if __name__ == "__main__":
    main()
