"""Check selected file EOLs and run explicit, isolated Batch 2 regression groups."""

import argparse
import ast
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Suite:
    name: str
    nodes: tuple[str, ...]
    required: bool = True
    extra_args: tuple[str, ...] = ()
    browser: bool = False
    requires_no_dotenv: bool = False

    def command(self) -> list[str]:
        return [
            sys.executable,
            "-m",
            "scripts.verify_integration",
            *self.nodes,
            *self.extra_args,
            "-q",
            "--tb=short",
        ]


T15_API = "tests/test_t15_allocation_unknown_verification_integration.py"
T15_EDGE = "tests/t15_allocation_unknown_browser.py"
T16_API = "tests/test_t16_manual_closure_integration.py"
T16_EDGE = "tests/t16_manual_closure_browser.py"
T17_API = "tests/test_t17_late_receipt_integration.py"
T17_EDGE = "tests/t17_late_receipt_browser.py"
HYGIENE_FILES = (
    T15_API,
    T15_EDGE,
    "apps/web/tests/t15-allocation-unknown.test.ts",
    T16_API,
    T16_EDGE,
    "apps/web/tests/t16-manual-closure.test.ts",
    "scripts/t16_manual_closure_browser.mjs",
    T17_API,
    T17_EDGE,
    "apps/web/tests/t17-late-receipt.test.ts",
    "scripts/t17_late_receipt_browser.mjs",
)

BATCH2_SUITES = (
    Suite("t14-api", ("tests/test_t14_paid_allocation_integration.py",)),
    Suite("t14-edge", ("tests/t14_paid_allocation_browser.py",), extra_args=("-s",), browser=True),
    Suite("t15-api", (T15_API,)),
    Suite("t15-edge", (T15_EDGE,), extra_args=("-s",), browser=True, requires_no_dotenv=True),
    Suite("t16-api", (T16_API,)),
    Suite("t16-edge", (T16_EDGE,), extra_args=("-s",), browser=True, requires_no_dotenv=True),
    Suite("t17-api", (T17_API,)),
    Suite("t17-edge", (T17_EDGE,), extra_args=("-s",), browser=True, requires_no_dotenv=True),
    Suite(
        "batch1-browser",
        ("tests/batch1_procurement_browser.py",),
        extra_args=("-s",),
        browser=True,
        requires_no_dotenv=True,
    ),
    Suite(
        "batch1-workspace-rules",
        (
            "tests/test_batch1_procurement_evidence.py",
            "tests/test_batch1_procurement_rules_integration.py",
            "tests/test_procurement_workspace_drafts_integration.py",
            "tests/test_procurement_inquiries_integration.py",
        ),
    ),
    Suite("d4", ("tests/test_d4_procurement_integration.py",)),
    Suite(
        "t12-t13",
        (
            "tests/test_t12_revision_integration.py",
            "tests/test_t13_revision_payment_integration.py",
        ),
    ),
    Suite(
        "p7-procurement-replay",
        ("tests/test_p7_procurement_integration.py", "tests/test_p7_initial_replay_integration.py"),
    ),
    Suite("p7-completion", ("tests/test_p7_completion_integration.py",)),
    Suite("p7-operations", ("tests/test_p7_operations_integration.py",)),
    Suite("p7-edges", ("tests/test_p7_edges_integration.py",), required=False),
    Suite(
        "p8-continuation",
        ("tests/test_p8_procurement_continuation_integration.py",),
        required=False,
    ),
    Suite("p8-paid-controls", ("tests/test_p8_paid_controls_integration.py",), required=False),
)

# Limit existing harness stores and the R12 exception to one per named scope and target.
REPO_ROOT = Path(__file__).resolve().parents[1]
HYGIENE_STORES = {
    REPO_ROOT / T15_API: {
        (
            ("test_r12_can_check_allocation_matches_object_authority", "object_policy"),
            "response.stream",
        ),
    },
    REPO_ROOT / T15_EDGE: {
        *(
            (("SupplierProxy", "__init__"), f"self.{name}")
            for name in ("client", "origin", "interrupt", "calls", "errors")
        ),
        (("SupplierProxy", "forward"), "self.interrupt"),
        (("exercise",), "proxy.interrupt"),
        (("T15BrowserApplication", "start_supplier"), "self.supplier"),
        (("test_read_only_allocation_verification_in_edge",), "app.browser_count"),
    },
}

OFFLINE_ENV = {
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


def command_text(command: list[str]) -> str:
    return subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)


def git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "--literal-pathspecs", *args],
        check=False,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )


def check_eol(files: list[str]) -> int:
    paths = list(dict.fromkeys(Path(os.path.relpath(file)).as_posix() for file in files))
    for path in paths:
        if path in {".", ".."} or path.startswith("../") or Path(path).is_dir():
            print(f"Expected an explicit file under the current directory: {path}", file=sys.stderr)
            return 1

    result = git("ls-files", "--eol", "-z", "--", *paths)
    if result.returncode:
        print(result.stderr, end="", file=sys.stderr)
        return result.returncode
    tracked = {}
    for entry in result.stdout.split("\0"):
        if entry:
            metadata, path = entry.split("\t", 1)
            index, worktree, *_ = metadata.split()
            tracked[path] = (index, worktree)

    failed = False
    for path in paths:
        if path not in tracked:
            print(f"SKIP untracked: {path}")
            continue
        index, worktree = tracked[path]
        if index[2:] != worktree[2:]:
            print(f"EOL mismatch: {path}: {index} {worktree}", file=sys.stderr)
            failed = True
        else:
            print(f"{path}: {index} {worktree}")
    if not tracked:
        return 0

    # Treat a terminal CR in CRLF files as part of the newline, not trailing whitespace.
    check = git("-c", "core.whitespace=cr-at-eol", "diff", "--check", "--", *tracked)
    if check.returncode or check.stdout or check.stderr:
        print(check.stdout + check.stderr, end="", file=sys.stderr)
        failed = True
    for flags in (("--stat",), ("-w", "--stat")):
        print(command_text(["git", "diff", *flags, "--", *tracked]))
        result = git("diff", *flags, "--", *tracked)
        print(result.stdout, end="")
        if result.returncode:
            print(result.stderr, end="", file=sys.stderr)
            failed = True
    return int(failed)


def python_hygiene(path: Path, source: str) -> tuple[int, str] | None:
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as exc:
        return exc.lineno or 1, exc.msg

    allowed = set(HYGIENE_STORES.get(path.resolve(), ()))
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    for node in ast.walk(tree):
        if (
            any(
                getattr(node, field, None) == "monkeypatch"
                for field in ("id", "arg", "attr", "name", "asname", "rest")
            )
            or "monkeypatch" in getattr(node, "names", ())
            or (isinstance(node, ast.alias) and "monkeypatch" in node.name.split("."))
        ):
            return node.lineno, "monkeypatch is not allowed"

        match node:
            case ast.Attribute(
                value=ast.Name(id="response") | ast.Attribute(attr="response"), attr="text"
            ):
                return node.lineno, "use structured response assertions instead of response.text"
            case ast.Attribute(value=ast.Attribute(attr="state"), attr="settings", ctx=ast.Store()):
                continue
            case ast.Attribute(ctx=ast.Store()):
                scope = []
                parent = parents.get(node)
                while parent is not None:
                    if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        scope.append(parent.name)
                    parent = parents.get(parent)
                target = ast.unparse(node)
                store = (tuple(reversed(scope)), target)
                if store not in allowed:
                    return node.lineno, f"attribute patching is not allowed: {target}"
                allowed.remove(store)
    return None


def check_hygiene(files: list[str]) -> int:
    for file in files:
        path = Path(file)
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            print(f"{file}:1: {exc}", file=sys.stderr)
            return 1
        issue = None
        match path.suffix.lower():
            case ".py":
                issue = python_hygiene(path, source)
            case ".ts" | ".tsx" | ".js" | ".mjs":
                if match := re.search(r"\bstubs\s*:", source):
                    issue = (
                        source.count("\n", 0, match.start()) + 1,
                        "Vue Test Utils component stubs are not allowed",
                    )
            case _:
                issue = (1, "expected a Python or TypeScript/JavaScript test file")
        if issue:
            line, reason = issue
            print(f"{file}:{line}: {reason}", file=sys.stderr)
            return 1
    print(f"Hygiene passed ({len(files)} files)")
    return 0


def suite_cwd(suite: Suite, root: Path, batch1_cwd: Path) -> Path:
    return batch1_cwd if suite.requires_no_dotenv else root


def list_suites(root: Path, batch1_cwd: Path) -> None:
    for suite in BATCH2_SUITES:
        kind = "required" if suite.required else "optional"
        cwd = suite_cwd(suite, root, batch1_cwd)
        print(f"{suite.name} ({kind})")
        for node in suite.nodes:
            presence = "present" if (cwd / node).is_file() else "missing"
            print(f"  {presence}: {node}")


def run_suites(args: argparse.Namespace, root: Path, batch1_cwd: Path) -> int:
    planned = []
    for suite in BATCH2_SUITES:
        if args.only and suite.name not in args.only:
            continue
        if args.no_browser and suite.browser:
            print(f"SKIP {suite.name}: browser disabled")
            continue
        cwd = suite_cwd(suite, root, batch1_cwd)
        if suite.requires_no_dotenv and (cwd / ".env").exists():
            print(f"{suite.name}: .env exists in {cwd}; use a .env-free cwd", file=sys.stderr)
            return 1
        missing = [node for node in suite.nodes if not (cwd / node).is_file()]
        if missing:
            message = f"{suite.name}: missing {', '.join(missing)}"
            if suite.required or args.strict_optional:
                print(message, file=sys.stderr)
                return 1
            print(f"SKIP {message}")
            continue
        planned.append((suite, cwd))

    env = {**os.environ, **OFFLINE_ENV}
    env.pop("T14_SOURCE", None)
    if args.dry_run:
        print("Environment overrides:")
        for key, value in OFFLINE_ENV.items():
            print(f"  {key}={value!r}")
        print("  T14_SOURCE unset")
    for suite, cwd in planned:
        command = suite.command()
        print(f"{suite.name} (cwd: {cwd}): {command_text(command)}", flush=True)
        if not args.dry_run:
            status = subprocess.run(command, cwd=cwd, env=env, check=False).returncode
            if status:
                print(f"{suite.name}: exit code {status}", file=sys.stderr)
                return status
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--eol", nargs="+", metavar="FILE")
    parser.add_argument(
        "--hygiene",
        nargs="*",
        metavar="FILE",
        help="check test hygiene (default: T15/T16/T17 test files)",
    )
    parser.add_argument(
        "--list", action="store_true", help="list all suites and test file presence"
    )
    parser.add_argument("--suites", action="store_true", help="run selected isolated suites")
    parser.add_argument(
        "--dry-run", action="store_true", help="print suite commands without running"
    )
    parser.add_argument("--only", nargs="+", metavar="NAME")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--strict-optional", action="store_true")
    parser.add_argument("--batch1-browser-cwd", type=Path, metavar="PATH")
    args = parser.parse_args(argv)
    if not (args.eol or args.hygiene is not None or args.list or args.suites):
        parser.error("specify at least one of --eol, --hygiene, --list, or --suites")
    unknown = set(args.only or ()) - {suite.name for suite in BATCH2_SUITES}
    if unknown:
        parser.error(f"unknown suite name(s): {', '.join(sorted(unknown))}")

    try:
        root = Path.cwd()
        batch1_cwd = (args.batch1_browser_cwd or root).resolve()
        if args.eol and (status := check_eol(args.eol)):
            return status
        if args.hygiene is not None and (
            status := check_hygiene(args.hygiene or list(HYGIENE_FILES))
        ):
            return status
        if args.list:
            list_suites(root, batch1_cwd)
        return run_suites(args, root, batch1_cwd) if args.suites else 0
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
