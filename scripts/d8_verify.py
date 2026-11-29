"""D8 command evidence, with tracked and untracked source/configuration fingerprints."""

import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from scripts.d6_verify import fingerprint

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "tmp/d8-20261109"


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    name, *command = sys.argv[1:]
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    record = dict(command=command, started=datetime.now(UTC).isoformat(), source=fingerprint())
    env = {**os.environ, "PYTHONUTF8": "1", "PLANNING_PROVIDERS": "[]"}
    runtime = EVIDENCE / "runtime"
    runtime.mkdir(exist_ok=True)
    env.update(
        TMP=str(runtime),
        TEMP=str(runtime),
        DATABASE_URL="postgresql://caseflow_verify:isolated_verify_only@127.0.0.1:15432/postgres",
        REDIS_URL="redis://127.0.0.1:16379/0",
        PGCONNECT_TIMEOUT="5",
    )
    env["NO_PROXY"] = ",".join(filter(None, [env.get("NO_PROXY"), "127.0.0.1", "localhost", "::1"]))
    if env.get("CASEFLOW_D8_SMOKE_APPROVED") == "yes":
        env.pop("PLANNING_PROVIDERS", None)
    record["configuration"] = dict(
        dotenv_sha256=hashlib.sha256((ROOT / ".env").read_bytes()).hexdigest(),
        timezone="Asia/Shanghai",
        real_model_opt_in=env.get("CASEFLOW_D8_SMOKE_APPROVED") == "yes",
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
    print((EVIDENCE / (name + ".log")).read_text(encoding="utf-8")[-5500:])
    raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
