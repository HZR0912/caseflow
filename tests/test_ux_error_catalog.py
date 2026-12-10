"""Keep the web catalog in sync with stable assistant and procurement errors."""

import ast
import re
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CODE = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+")


def literals(node):
    return {
        child.value
        for child in ast.walk(node)
        if isinstance(child, ast.Constant) and isinstance(child.value, str)
    }


def call_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def assigned(node):
    if isinstance(node, ast.Assign):
        return [call_name(target) for target in node.targets], node.value
    if isinstance(node, ast.AnnAssign) and node.value:
        return [call_name(node.target)], node.value
    return [], None


def test_assistant_error_catalog_covers_backend():
    paths = [ROOT / "apps/api/assistant.py", ROOT / "apps/api/workspace.py"]
    paths.extend((ROOT / "core/assistant").rglob("*.py"))
    paths.extend((ROOT / "core/procurement").rglob("*.py"))
    trees = {
        path.stem: ast.parse(path.read_text(encoding="utf-8"), filename=str(path)) for path in paths
    }
    constants = defaultdict(set)
    expected = set()
    stages = set()
    intake_statuses = set()
    for module, tree in trees.items():
        for node in ast.walk(tree):
            names, value = assigned(node)
            if names and isinstance(value, ast.Constant) and isinstance(value.value, str):
                for name in names:
                    if name.isupper():
                        constants[name].add(value.value)
                if module == "assistant" and "stage" in names:
                    stages.add(value.value)
            if isinstance(value, ast.Dict):
                if "REASON_KINDS" in names:
                    expected.update(
                        key.value for key in value.keys if isinstance(key, ast.Constant)
                    )
                if "_PREVIEW_ERROR_CODES" in names:
                    expected.update(literals(value))
                if module == "procurement_readiness" and "REASONS" in names:
                    expected.update(f"assistant_procurement_{key.value}" for key in value.keys)
            if module == "assistant" and isinstance(node, ast.Dict):
                for key, val in zip(node.keys, node.values, strict=True):
                    if isinstance(key, ast.Constant) and key.value == "status":
                        intake_statuses.update(
                            literals(val)
                            & {
                                "not_handled",
                                "clarify",
                                "condition_not_met",
                                "forbidden",
                                "unavailable",
                            }
                        )

    for module, tree in trees.items():
        if module == "workspace":  # Imported constants only; not every workspace route.
            continue
        for node in ast.walk(tree):
            args = []
            if isinstance(node, ast.Call):
                name = call_name(node.func)
                if name in {"ApprovalError", "HTTPException", "_intake_failure"}:
                    args.extend(node.args[1:2])
                    args.extend(
                        kw.value for kw in node.keywords if kw.arg in {"detail", "code", "reason"}
                    )
                elif name in {"EvidenceError"}:
                    args.extend(node.args[:1])
            for arg in args:
                expected.update(literals(arg))
                for expr in ast.walk(arg):
                    expected.update(constants.get(call_name(expr), ()))

    # Closed result families used by the API's intake and the draft/workspace planner.
    expected.update(
        f"assistant_procurement_{status}" for status in intake_statuses | {"deferred_assignment"}
    )
    expected.update(
        f"procurement_{stage}_{ending}" for stage in stages for ending in ("denied", "unavailable")
    )
    catalog = (ROOT / "apps/web/src/assistantErrors.ts").read_text(encoding="utf-8")
    translated = set(
        re.findall(r'^  (\w+): "[^"\n]*[\u3400-\u9fff][^"\n]*",$', catalog.split("});", 1)[0], re.M)
    )
    expected = {code for code in expected if CODE.fullmatch(code)}
    assert not (missing := expected - translated), "Untranslated codes:\n" + "\n".join(
        sorted(missing)
    )
