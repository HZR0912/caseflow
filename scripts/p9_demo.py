"""Replay P9 matrix through the existing isolated integration runner."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from eval.scenarios import load_service_suite

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ids", nargs="+", help="matrix IDs, e.g. A01 M05")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--pages", action="store_true", help="only actual browser test nodes")
    parser.add_argument("--output", type=Path, default=Path("tmp/p9-replay"))
    args = parser.parse_args()
    suite = load_service_suite(ROOT / "eval/suites/p9_services.json")
    known = {case.id for case in suite.scenarios}
    if args.ids and set(args.ids) - known:
        parser.error("unknown matrix IDs: " + ",".join(sorted(set(args.ids) - known)))
    cases = [case for case in suite.scenarios if not args.ids or case.id in args.ids]
    nodes = list(dict.fromkeys(node for case in cases for node in case.nodes))
    files = {node for node in nodes if "::" not in node}
    nodes = [node for node in nodes if "::" not in node or node.split("::", 1)[0] not in files]
    if args.pages:
        nodes = [node for node in nodes if "_browser_acceptance.py" in node]
    if not nodes:
        parser.error("selection contains no executable nodes")
    if args.list:
        print(json.dumps([case.model_dump() for case in cases], ensure_ascii=False, indent=2))
        return
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    command = [
        sys.executable,
        "-m",
        "scripts.verify_integration",
        *nodes,
        "-p",
        "scripts.p9_evidence",
        "-v",
        "--tb=short",
        "-rA",
        f"--junitxml={output / 'results.xml'}",
    ]
    (output / "selection.json").write_text(
        json.dumps(
            {
                "cases": [case.model_dump() for case in cases],
                "pages_only": args.pages,
                "command": command,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "PLANNING_PROVIDERS": "[]",
        "CASEFLOW_P9_EVIDENCE": str(output / "evidence"),
    }
    with (output / "run.log").open("w", encoding="utf-8") as log:
        result = subprocess.run(command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
    print(f"P9 exit={result.returncode}; evidence: {output}")
    raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
