"""Join fresh JUnit evidence against the collected P9 matrix; missing stays missing."""

import argparse
import json
import xml.etree.ElementTree as ET
from pathlib import Path

from eval.scenarios import load_service_suite


def matches(node, selector):
    return node == selector or node.startswith(selector + "::") or node.startswith(selector + "[")


def summarize(collection, xml_paths, suite):
    results = {}
    for path in xml_paths:
        for case in ET.parse(path).iter("testcase"):
            node = case.attrib["classname"].replace(".", "/") + ".py::" + case.attrib["name"]
            outcome = next(
                (name for name in ("failure", "error", "skipped") if case.find(name) is not None),
                "passed",
            )
            results[node] = {"outcome": outcome, "source": str(path)}
    rows = []
    for case in suite.scenarios:
        expected = sorted(
            {node for node in collection if any(matches(node, s) for s in case.nodes)}
        )
        missing_selectors = [s for s in case.nodes if not any(matches(n, s) for n in collection)]
        evidence = {node: results.get(node, {"outcome": "not_run"}) for node in expected}
        passed = (
            bool(expected)
            and not missing_selectors
            and all(result["outcome"] == "passed" for result in evidence.values())
        )
        rows.append(
            {
                "id": case.id,
                "title": case.title,
                "passed": passed,
                "missing_selectors": missing_selectors,
                "tests": evidence,
            }
        )
    return {
        "model_quality": "not_evaluated_by_this_service_report",
        "complete": all(row["passed"] for row in rows),
        "matrix": rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", required=True, type=Path)
    parser.add_argument(
        "--xml",
        required=True,
        nargs="+",
        type=Path,
        help="chronological order; later explicit reruns supersede, originals retained",
    )
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("output exists; preserve previous evidence")
    report = summarize(
        json.loads(args.collection.read_text(encoding="utf-8")),
        args.xml,
        load_service_suite(Path("eval/suites/p9_services.json")),
    )
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        "matrix passed", sum(row["passed"] for row in report["matrix"]), "/", len(report["matrix"])
    )
    raise SystemExit(0 if report["complete"] else 1)


if __name__ == "__main__":
    main()
