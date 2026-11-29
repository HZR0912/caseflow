"""C8 offline plan, explicit rehearsal, or a single separately approved paid launch."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from decimal import ROUND_UP, Decimal
from pathlib import Path
from urllib.parse import urlsplit

from apps.api.settings import PlanningProvider, Settings
from core.assistant.protocol import MAX_INPUT_BYTES, MAX_OUTPUT_TOKENS

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "tmp/c8-paid-20261118"
BATCH = "c8-paid-20261118"
MANIFEST = ROOT / "scripts/c8_paid_samples.json"
FROZEN_SHA256 = "b35118dbdc56063ea912dbc0dc21ee2f57d5f9598bae557f53fd3880304bf5e4"
PER_SENTENCE = 3
TOTAL = 24
UNIT = Decimal("0.00000001")


def samples():
    raw = MANIFEST.read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(raw).hexdigest() != FROZEN_SHA256:
        raise SystemExit("C8 frozen sample digest mismatch")
    cases = json.loads(raw)
    sentences = [turn for case in cases for turn in case["turns"]]
    if len(cases) != 7 or len(sentences) != 8 or len({s["id"] for s in sentences}) * 3 != TOTAL:
        raise SystemExit("C8 fixed scenario or sentence count mismatch")
    return cases


def configured_provider() -> PlanningProvider | None:
    try:
        p = next(iter(Settings().planning_providers), None)
        if p is None:
            return None
        u = urlsplit(p.base_url)
        rates = (p.input_usd_per_million, p.output_usd_per_million)
        if (
            p.api_key.get_secret_value().strip()
            and p.model.strip()
            and u.scheme == "https"
            and u.hostname
            and not (u.username or u.password or u.query or u.fragment)
            and all(r is not None and Decimal(str(r)).is_finite() and r >= 0 for r in rates)
            and any(r for r in rates)
        ):
            return p
    except (ValueError, TypeError, AttributeError):
        pass  # Settings validation errors can include input values.
    return None


def per_call(p):
    return (
        (
            Decimal(MAX_INPUT_BYTES + 1024) * Decimal(str(p.input_usd_per_million))
            + Decimal(MAX_OUTPUT_TOKENS) * Decimal(str(p.output_usd_per_million))
        )
        / 1_000_000
    ).quantize(UNIT, rounding=ROUND_UP)


def plan(provider):
    amount = per_call(provider) if provider else None
    return {
        "batch": BATCH,
        "scenarios": len(samples()),
        "sentences": TOTAL // PER_SENTENCE,
        "max_routes_per_entry": 1,
        "max_investigations_per_sentence": 1,
        "max_calls_per_sentence_including_route": PER_SENTENCE,
        "max_batch_calls": TOTAL,
        "max_input_budget_units_per_call": MAX_INPUT_BYTES + 1024,
        "max_output_tokens_per_call": MAX_OUTPUT_TOKENS,
        "reservation_per_call_usd": str(amount) if amount is not None else None,
        "reservation_per_sentence_usd": str(amount * PER_SENTENCE) if amount else None,
        "reservation_batch_usd": str(amount * TOTAL) if amount else None,
        "provider": "available" if provider else "unavailable",
        "provider_invoice_usd": None,
    }


def isolation(database, redis, *, test=False):
    d, r = urlsplit(database), urlsplit(redis)
    database_ok = (
        bool(re.fullmatch(r"/caseflow_verify_[a-f0-9]{32}", d.path))
        if test
        else d.path == "/postgres"
    )
    return (
        d.scheme == "postgresql"
        and d.netloc.rsplit("@", 1)[-1] == "127.0.0.1:55942"
        and database_ok
        and not (d.query or d.fragment)
        and r.geturl() == "redis://127.0.0.1:55943/4"
    )


def claim(path):
    try:
        with path.open("x", encoding="utf-8") as file:
            file.write(BATCH + "\n")
            file.flush()
            os.fsync(file.fileno())
    except FileExistsError:
        raise SystemExit(
            "C8 paid batch already claimed; reconcile evidence, do not retry"
        ) from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--rehearse", action="store_true")
    mode.add_argument("--paid", action="store_true")
    parser.add_argument("--approve")
    args = parser.parse_args()
    if (args.paid and args.approve != BATCH) or (not args.paid and args.approve is not None):
        raise SystemExit("C8 paid launch requires explicit batch-specific approval")
    provider = configured_provider()
    limits = plan(provider)
    print(json.dumps(limits, indent=2), flush=True)
    if not (args.paid or args.rehearse):
        return 0
    if args.paid and (not provider or per_call(provider) * TOTAL > 100):
        raise SystemExit("C8 provider or pricing unavailable for a capped test")
    if not isolation(os.getenv("DATABASE_URL", ""), os.getenv("REDIS_URL", "")):
        raise SystemExit("C8 requires the dedicated local PG and Redis instance")
    OUTPUT.mkdir(parents=True, exist_ok=True)
    if args.paid:
        claim(OUTPUT / "paid.launch")
    run = Path(tempfile.mkdtemp(prefix="paid-" if args.paid else "rehearsal-", dir=OUTPUT))
    (run / "limits.json").write_text(json.dumps(limits, indent=2), encoding="utf-8")
    print(f"C8 evidence: {run}", flush=True)
    env = {
        **os.environ,
        "C8_PAID_RUN": str(run),
        "C8_PAID_APPROVAL": BATCH if args.paid else "",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTEST_ADDOPTS": "",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }
    commands = [
        (
            "typecheck",
            ROOT,
            [
                "node",
                "apps/web/node_modules/vue-tsc/bin/vue-tsc.js",
                "--noEmit",
                "-p",
                "apps/web/tsconfig.json",
            ],
        ),
        (
            "build",
            ROOT / "apps/web",
            ["node", "node_modules/vite/bin/vite.js", "build", "--outDir", str(run / "web")],
        ),
        (
            "page",
            ROOT,
            [
                sys.executable,
                "-m",
                "scripts.verify_integration",
                "tests/c8_paid_page.py",
                "-p",
                "pytest_asyncio.plugin",
                "-p",
                "no:cacheprovider",
                "-q",
                "-s",
                "--tb=short",
            ],
        ),
    ]
    for label, cwd, command in commands:
        with (run / f"{label}.log").open("xb") as log:
            status = subprocess.run(
                command, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT, check=False
            ).returncode
        print(f"{label}: exit {status}", flush=True)
        if status:
            return status
    return 0


if __name__ == "__main__":
    sys.exit(main())
