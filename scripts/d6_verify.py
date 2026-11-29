"""D6 evidence runner: retain each command, exit code and the complete worktree fingerprint."""

import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "tmp/d6-20261108"


def fingerprint():
    paths = (
        subprocess.check_output(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=ROOT
        )
        .decode()
        .split("\0")
    )
    files = {}
    for name in sorted(set(paths)):
        path = ROOT / name
        relevant = name.startswith(
            ("apps/", "core/", "scripts/", "tests/", "migrations/", "policies/", "data/")
        ) or name in {"pyproject.toml", "uv.lock", "docker-compose.yml", ".env.example"}
        if relevant and path.is_file():
            files[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return dict(
        head=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT).decode().strip(),
        files=files,
        sha256=hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest(),
    )


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    name, *command = sys.argv[1:]
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    record = dict(command=command, started=datetime.now(UTC).isoformat(), source=fingerprint())
    env = {**os.environ, "PYTHONUTF8": "1", "PLANNING_PROVIDERS": "[]"}
    runtime = EVIDENCE / "runtime"
    runtime.mkdir(exist_ok=True)
    env.update(TMP=str(runtime), TEMP=str(runtime))
    env.update(
        DATABASE_URL="postgresql://caseflow_verify:isolated_verify_only@127.0.0.1:15432/postgres",
        REDIS_URL="redis://127.0.0.1:16379/0",
        PGCONNECT_TIMEOUT="5",
    )
    if os.environ.get("CASEFLOW_D6_SMOKE_APPROVED") == "yes":
        env.pop("PLANNING_PROVIDERS", None)
    keys = (
        "DATABASE_URL",
        "REDIS_URL",
        "OPA_URL",
        "PLANNING_PROVIDERS",
        "ASSISTANT_MODEL_ENABLED",
        "CASEFLOW_D6_SMOKE_APPROVED",
    )
    record["configuration"] = dict(
        environment_sha256=hashlib.sha256(
            json.dumps({key: env.get(key) for key in keys}, sort_keys=True).encode()
        ).hexdigest(),
        dotenv_sha256=hashlib.sha256((ROOT / ".env").read_bytes()).hexdigest(),
        timezone="Asia/Shanghai",
        real_model_opt_in=env.get("CASEFLOW_D6_SMOKE_APPROVED") == "yes",
    )
    env["PATH"] = str(Path(os.environ["LOCALAPPDATA"]) / "Programs/opa") + os.pathsep + env["PATH"]
    if command[0] == "python":
        command[0] = sys.executable
    if command[0] in {"npm", "npx"} and os.name == "nt":
        command[0] += ".cmd"
    with (EVIDENCE / (name + ".log")).open("x", encoding="utf-8") as log:
        result = subprocess.run(command, cwd=ROOT, env=env, stdout=log, stderr=log)
    record.update(
        exit_code=result.returncode,
        finished=datetime.now(UTC).isoformat(),
        source_after=fingerprint(),
    )
    with (EVIDENCE / (name + ".json")).open("x", encoding="utf-8") as out:
        json.dump(record, out, ensure_ascii=False, indent=2)
    print(json.dumps({k: v for k, v in record.items() if k not in {"source", "source_after"}}))
    print("source_before=" + record["source"]["sha256"])
    print("source_after=" + record["source_after"]["sha256"])
    print((EVIDENCE / (name + ".log")).read_text(encoding="utf-8")[-7000:])
    raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
