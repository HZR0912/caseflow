"""Execute the frozen D9 module selection in four disjoint, owned verification DBs."""

import json
import subprocess
import sys

from scripts.d9_regression import OUT, ROOT


def main():
    index = int(sys.argv[1])
    assert 0 <= index < 4
    original = json.loads((OUT / "regression-r1-selection.json").read_text(encoding="utf-8"))
    selected = original["modules"][index::4]
    nodes = [n for n in original["unique_nodeids"] if n.split("::")[0] in selected]
    with (OUT / f"regression-final-shard-{index}-selection.json").open(
        "x", encoding="utf-8"
    ) as out:
        json.dump(dict(modules=selected, unique_nodeids=nodes, index=index, count=4), out, indent=2)
    print(f"Frozen shard {index}: {len(selected)} modules / {len(nodes)} unique nodes", flush=True)
    raise SystemExit(
        subprocess.call(
            [
                sys.executable,
                "-m",
                "scripts.verify_integration",
                *selected,
                "-m",
                "integration",
                "-q",
                "--tb=short",
            ],
            cwd=ROOT,
        )
    )


if __name__ == "__main__":
    main()
