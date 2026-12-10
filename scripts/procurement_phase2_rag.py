"""Opt-in, isolated phase-two DashScope evaluation (never a default test side effect)."""

import argparse
import contextlib
import io
import json
import logging
import math
import os
import re
import runpy
import subprocess
import sys
import tempfile
from pathlib import Path
from threading import Lock
from time import monotonic
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
import psycopg
from core.rag import embedder
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "eval/results/procurement-v2-phase2-rag-live.json"
OPT_IN = "CASEFLOW_PHASE2_RAG_LIVE"
DEFAULT_BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1"
HOSTS = {"dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com"}
NAME = "dashscope:text-embedding-v3"
MAX_REQUESTS = 85


class Rejected(RuntimeError):
    """Fixed diagnostic; no untrusted exception text or response data."""


def need(condition, code):
    if not condition:
        raise Rejected(code)


def validated_base(value):
    try:
        parsed = urlsplit(value)
        valid = (
            parsed.scheme == "https"
            and parsed.hostname in HOSTS
            and parsed.netloc in {parsed.hostname, f"{parsed.hostname}:443"}
            and parsed.path.rstrip("/") == "/compatible-mode/v1"
            and "?" not in value
            and "#" not in value
            and not any(ch.isspace() for ch in value)
        )
    except ValueError:
        valid = False
    need(valid, "invalid-dashscope-endpoint")
    return value.rstrip("/")


def secret_values():
    values = dotenv_values(ROOT / ".env", interpolate=False)
    key = (values.get("DASHSCOPE_API_KEY") or "").strip()
    need(key and not any(ch.isspace() for ch in key), "dashscope-key-unconfigured")
    return {
        "DASHSCOPE_API_KEY": key,
        "DASHSCOPE_BASE_URL": validated_base(values.get("DASHSCOPE_BASE_URL") or DEFAULT_BASE),
    }


def isolated_database(url):
    parsed = urlsplit(url)
    need(
        parsed.scheme == "postgresql"
        and parsed.hostname == "127.0.0.1"
        and parsed.port == 15432
        and parsed.username == "caseflow_verify"
        and re.fullmatch(r"/caseflow_verify_[0-9a-f]{32}", parsed.path)
        and not parsed.query
        and not parsed.fragment,
        "rag-verifier-database-required",
    )
    return url


def check_schema(conn):
    need(
        conn.execute("SELECT version_num FROM alembic_version").fetchall()
        == [("0040_policy_context_prefix",)],
        "rag-revision-required",
    )
    columns = dict(
        conn.execute(
            "SELECT attname, format_type(atttypid, atttypmod) FROM pg_attribute "
            "WHERE attrelid='policy_chunks'::regclass "
            "AND attname IN ('embedding', 'context_prefix') AND NOT attisdropped"
        ).fetchall()
    )
    need(columns == {"embedding": "vector(1024)", "context_prefix": "text"}, "rag-schema-required")
    need(conn.execute("SELECT count(*) FROM policy_chunks").fetchone() == (0,), "rag-db-not-empty")


class MeteredEmbedder(embedder.DashScopeEmbedder):
    """Keep DashScope's batch contract while metering each request via the delegate."""

    def __init__(self, inner, limit):
        self.inner = inner
        self.name = inner.name
        self.limit = limit
        self.calls = self.failures = self.streak = 0
        self.last_http_status = None
        self.stop = None
        self._lock = Lock()

    def embed(self, texts):
        # PolicyStore may dispatch several vector routes to worker threads concurrently.
        with self._lock:
            return self._embed(texts)

    def _embed(self, texts):
        need(0 < len(texts) <= self.max_batch_size, "embedding-invalid-batch-size")
        if self.calls >= self.limit and not self.stop:
            self.stop = "embedding-request-cap"
        need(not self.stop, self.stop)
        self.calls += 1
        try:
            vectors = self.inner.embed(texts)
            need(valid_vectors(vectors, len(texts)), "embedding-invalid-vector")
        except Exception as exc:
            self.failures += 1
            self.streak += 1
            self.last_http_status = (
                exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            )
            if self.last_http_status in {401, 403, 429}:
                self.stop = "embedding-auth-or-rate-limit"
            if self.streak >= 2 and not self.stop:
                self.stop = "embedding-consecutive-failures"
            raise Rejected(self.stop or "embedding-request-failed") from None
        self.streak = 0
        self.last_http_status = 200
        return vectors

    def close(self):
        self.inner.close()


def valid_vectors(vectors, size):
    return len(vectors) == size and all(
        len(vector) == 1024
        and all(type(x) in (float, int) and math.isfinite(x) for x in vector)
        and 0 < math.hypot(*vector) < math.inf
        for vector in vectors
    )


def validate_report(payload):
    reports = payload.get("reports", [])
    hybrid = [r for r in reports if r.get("mode") == "online-hybrid"]
    need(
        len(reports) == 2 and sum(r.get("mode") == "offline-text" for r in reports) == 1,
        "rag-wrong-report-set",
    )
    need(len(hybrid) == 1, "rag-hybrid-required")
    (report,) = hybrid
    rows = report.get("rows", [])
    need(
        report.get("embedder") == NAME
        and report.get("top_k") == 5
        and report.get("n") == len(rows) == len({r.get("id") for r in rows}) == 48
        and report.get("online_vector_states") == {"hybrid": 48}
        and all(r.get("online_vector_state") == "hybrid" for r in rows),
        "rag-hybrid-incomplete",
    )
    need(report.get("failed_routes") == {}, "rag-failed-routes")
    need(
        report.get("offset_returned", 0) > 0 and report.get("offset_accuracy") == 1.0,
        "rag-invalid-offsets",
    )
    return report


def run_if_enabled(database_url, *, limit=MAX_REQUESTS, probe_only=False):
    """Run one probe in the child, then evaluate on the same budget unless probe_only."""
    if os.getenv(OPT_IN) != "1":
        return None
    need(0 < limit <= MAX_REQUESTS, "invalid-embedding-request-cap")
    url = isolated_database(database_url) if not probe_only else ""
    # Pass only explicitly allowed dotenv values, only to the evaluation child process.
    env = {
        k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP") if k in os.environ
    }
    env.update(secret_values())
    env[OPT_IN] = "1"
    env["CASEFLOW_PHASE2_RAG_DATABASE"] = url
    with tempfile.TemporaryDirectory() as temp:
        result = Path(temp) / "rag.json"
        child = subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.procurement_phase2_rag",
                "--child",
                str(limit),
                str(result),
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            check=False,
            timeout=600,
        )
        need(result.is_file(), "rag-child-no-result")
        payload = json.loads(result.read_text(encoding="utf-8"))
        if not probe_only:
            OUTPUT.parent.mkdir(parents=True, exist_ok=True)
            OUTPUT.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        need(child.returncode == 0 and payload.get("status") == "passed", "rag-child-failed")
        return payload


def child_main(url, limit, path):
    need(os.getenv(OPT_IN) == "1", "rag-opt-in-required")
    need(0 < limit <= MAX_REQUESTS, "invalid-embedding-request-cap")
    logging.disable(logging.CRITICAL)
    payload = {"status": "failed", "embedding_price": "unknown", "request_cap": limit}
    meter = None
    conn = None
    try:
        if url:
            conn = psycopg.connect(isolated_database(url), autocommit=True, connect_timeout=5)
            check_schema(conn)
        inner = embedder.make_online_embedder(
            api_key=os.environ["DASHSCOPE_API_KEY"],
            base_url=validated_base(os.environ["DASHSCOPE_BASE_URL"]),
        )
        need(isinstance(inner, embedder.DashScopeEmbedder) and inner.name == NAME, "wrong-embedder")
        meter = MeteredEmbedder(inner, limit)
        started = monotonic()
        try:
            meter.embed(["软件采购审批阈值"])
        finally:
            payload["probe"] = dict(
                http_status=meter.last_http_status,
                elapsed_ms=round(1000 * (monotonic() - started)),
                dimensions=1024 if not meter.failures else None,
            )
        if url:
            # Run the unmodified evaluator's module entrypoint in this dedicated child.
            report_path = path.with_suffix(".eval.json")
            argv = [
                "eval.run_rag_eval",
                "--database-url",
                url,
                "--top-k",
                "5",
                "--json",
                str(report_path),
            ]
            with (
                patch.object(embedder, "make_online_embedder", return_value=meter),
                patch.object(sys, "argv", argv),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                try:
                    runpy.run_module("eval.run_rag_eval", run_name="__main__")
                except SystemExit as exc:
                    payload["eval_exit"] = exc.code if isinstance(exc.code, int) else 1
            need(report_path.is_file(), "rag-eval-missing-report")
            payload.update(json.loads(report_path.read_text(encoding="utf-8")))
            need(payload.get("eval_exit") == 0, "rag-eval-gate-failed")
            report = validate_report(payload)
            total, embedded = conn.execute(
                "SELECT count(*), count(embedding) FROM policy_chunks"
            ).fetchone()
            payload["policy_chunks"] = dict(total=total, embedded=embedded)
            need(total == embedded == report["chunks"] and total > 0, "rag-db-vectors-incomplete")
            need(not meter.stop and not meter.failures, "rag-embedding-errors")
        payload["status"] = "passed"
    except Exception as exc:
        payload["failure"] = str(exc) if isinstance(exc, Rejected) else type(exc).__name__
    finally:
        if meter is not None:
            meter.close()
            payload.update(
                embedding_requests=meter.calls,
                embedding_failures=meter.failures,
                embedding_stop=meter.stop,
                last_http_status=meter.last_http_status,
            )
        if conn is not None:
            conn.close()
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return int(payload["status"] != "passed")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--probe", action="store_true")
    modes.add_argument("--child", nargs=2, metavar=("LIMIT", "RESULT"), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        if args.child:
            limit, result = args.child
            return child_main(
                os.getenv("CASEFLOW_PHASE2_RAG_DATABASE", ""), int(limit), Path(result)
            )
        result = run_if_enabled("", probe_only=True)
        print(json.dumps(result or {"status": "skipped"}, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(str(exc) if isinstance(exc, Rejected) else type(exc).__name__, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
