"""Explicit C8 test node, owned by scripts.verify_integration. Never collected by default."""

import asyncio
import json
import os
import re
import socket
import subprocess
from pathlib import Path

import httpx
import pytest
import uvicorn
from apps.api import approvals
from apps.api.assistant import routing_model, run_model
from apps.api.settings import PlanningProvider
from core.assistant.model import ConfiguredModel
from core.assistant.routing import RoutingModel
from scripts.c8_paid import (
    BATCH,
    OUTPUT,
    ROOT,
    TOTAL,
    claim,
    configured_provider,
    isolation,
    per_call,
    plan,
    samples,
)
from scripts.c8_paid_guard import Budget, Flow, Stop, accounting
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles

from tests.test_p0_p1_http_closure import closed, opa_server
from tests.test_p7_procurement_integration import procurement

__all__ = ["closed", "opa_server", "procurement"]
pytestmark = pytest.mark.integration


def stub(sentence, phase, call):
    if phase == "route":
        return {"schema_version": 1, "kind": "business", "business": "procurement", "second": None}
    if sentence == "S08":
        return {"intent": "offboarding", "questions": ["effective_date"]}
    result = {"intent": "procurement"}
    if sentence in {"S02", "S06"}:
        result["questions"] = ["quantity"]
    elif sentence == "S03":
        result["questions"] = ["purpose"]
    elif sentence == "S05":
        result.update(
            {"queries": [{"tool": "catalog", "query": "c8-nebula-compiler-404"}]}
            if call == 1
            else {"questions": ["select_item"]}
        )
    elif call == 1:
        result["queries"] = [{"tool": "catalog", "query": "ci-seat"}]
    elif call == 2:
        result["queries"] = [{"tool": "licenses", "ref": "e1.0"}]
    else:
        result["candidate"] = {"action": "request_quote", "evidence": ["e1.0", "e2"]}
        result["procurement_goal"] = {
            "quantity_text": "一席",
            "purpose_text": "研发构建",
            "items": ["e1.0"],
            "people": [],
        }
    return result


def scrub(value, provider):
    if isinstance(value, str):
        for secret in (provider.api_key.get_secret_value(), provider.base_url.rstrip("/")):
            if secret:
                value = value.replace(secret, "[redacted]")
        return re.sub(r"(?i)(?:https?://|Bearer\s+)[^\s\"'<>]+", "[redacted]", value)
    if isinstance(value, list):
        return [scrub(v, provider) for v in value]
    if isinstance(value, dict):
        return {
            scrub(k, provider): scrub(v, provider)
            for k, v in value.items()
            if k.casefold()
            not in {"authorization", "headers", "request_headers", "api_key", "base_url"}
        }
    return value


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


@pytest.fixture
def context():
    assert isolation(os.environ["DATABASE_URL"], os.environ["REDIS_URL"], test=True)
    output = Path(os.environ["C8_PAID_RUN"]).resolve()
    assert output.parent == OUTPUT.resolve() and (output / "limits.json").is_file()
    paid = os.environ.get("C8_PAID_APPROVAL") == BATCH
    if paid:
        assert (
            output.name.startswith("paid-")
            and (OUTPUT / "paid.launch").read_text().strip() == BATCH
        )
        provider = configured_provider()
        assert provider is not None
        assert json.loads((output / "limits.json").read_text()) == plan(provider)
        claim(OUTPUT / "transport.launch")
    else:
        assert output.name.startswith("rehearsal-")
        provider = PlanningProvider(
            name="c8-double",
            model="fixture",
            api_key="synthetic-double-only",
            base_url="https://c8.invalid",
            input_usd_per_million=1,
            output_usd_per_million=1,
        )
    return output, paid, provider


async def counts(c):
    async with c["service"].connection() as conn:
        return await (
            await conn.execute(
                "SELECT (SELECT count(*) FROM approval_requests) AS approvals, "
                "(SELECT count(*) FROM assistant_confirmations) AS confirmations, "
                "(SELECT count(*) FROM assistant_submissions) AS submissions, "
                "(SELECT count(*) FROM assistant_proposals) AS proposals, "
                "(SELECT count(*) FROM mockcorp_ledger WHERE tenant=%s "
                "AND entry_type IN ('purchase','refund')) AS business_ledger_entries",
                (c["tenant"],),
            )
        ).fetchone()


async def test_c8_page(context, procurement, monkeypatch):
    output, paid, provider = context
    c = procurement
    api = c["api"]
    fixtures = samples()
    flow = Flow(fixtures)
    cross_turn = {}
    ledger = output / "model-attempts.jsonl"
    budget = Budget(ledger, flow, per_call(provider))
    unit = float(per_call(provider))
    settings = c["holder"][0].model_copy(
        update={
            "planning_providers": [provider],
            "assistant_model_enabled": True,
            "assistant_budget_unlimited": False,
            "assistant_budget_id": BATCH,
            "assistant_budget_usd": float(per_call(provider) * TOTAL),
            "assistant_round_usd": 3 * unit,
        }
    )
    c["holder"][0] = api.state.settings = settings
    web = output / "web"
    monkeypatch.setattr(approvals, "WEB_DIST", web)
    api.router.routes.insert(0, Mount("/approval-assets", app=StaticFiles(directory=web)))

    async def enforce(request, call_next):
        sentence = request.headers.get("X-C8-Sentence")
        try:
            body = await request.json() if request.method == "POST" else None
            request.state.c8 = (
                sentence,
                flow.admit(request.method, request.url.path, sentence, body),
            )
        except (Stop, ValueError, KeyError) as exc:
            code = exc.detail if isinstance(exc, Stop) else "c8_invalid_payload"
            flow.blocks.append(code)
            return JSONResponse({"detail": code}, status_code=409)
        return await call_next(request)

    def bind(base):
        class Model(base):
            mode = "model" if paid else "test_model"

            def __init__(self, sentence, phase):
                self.sentence, self.phase = sentence, phase
                super().__init__(settings)

            async def complete(self, model_context):
                _, fixture, _ = flow.turns[self.sentence]
                source = fixture.get("quantity_from")
                span = fixture.get("quantity_span")
                if source:
                    prior = flow.turns[source][1]["text"]
                    if (
                        model_context.get("history") != [prior]
                        or span not in prior
                        or model_context["user"]["content"] != fixture["text"]
                        or span in fixture["text"]
                    ):
                        raise Stop("quantity_history_mismatch")
                    cross_turn.setdefault(
                        self.sentence,
                        {
                            "quantity_from": source,
                            "literal": span,
                            "in_history_only": True,
                            "model_returned_history_literal": False,
                        },
                    )

                def fake(_request):
                    body = stub(self.sentence, self.phase, budget.count[self.sentence])
                    return httpx.Response(
                        200,
                        json={
                            "choices": [
                                {"message": {"content": json.dumps(body)}, "finish_reason": "stop"}
                            ],
                            "usage": {"prompt_tokens": 80, "completion_tokens": 30},
                        },
                    )

                transport = (
                    httpx.AsyncHTTPTransport(retries=0) if paid else httpx.MockTransport(fake)
                )
                async with httpx.AsyncClient(
                    transport=transport, follow_redirects=False, trust_env=False
                ) as client:
                    self.client = client
                    reply = await budget.invoke(
                        self.sentence, self.phase, self, model_context, super().complete
                    )
                if source:
                    try:
                        goal = json.loads(reply.content).get("procurement_goal") or {}
                    except (ValueError, AttributeError):
                        goal = {}
                    if isinstance(goal, dict) and goal.get("quantity_text") == span:
                        cross_turn[self.sentence]["model_returned_history_literal"] = True
                return reply

        from fastapi import Request

        def dependency(request: Request):
            return Model(*request.state.c8)

        return dependency

    api.dependency_overrides.update(
        {routing_model: bind(RoutingModel), run_model: bind(ConfiguredModel)}
    )
    before = c["store"].snapshot(c["tenant"])
    old_counts = await counts(c)
    evidence = {}
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        wrapped = BaseHTTPMiddleware(api, dispatch=enforce)
        server = uvicorn.Server(
            uvicorn.Config(wrapped, lifespan="off", access_log=False, log_level="critical")
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    assert not task.done(), "C8 local API failed to start"
                    await asyncio.sleep(0.05)
            browser_config = output / "browser-input.json"
            save(browser_config, {"base": base, "cases": fixtures, "rehearsal": not paid})
            env = {
                k: os.environ[k]
                for k in (
                    "PATH",
                    "SystemRoot",
                    "WINDIR",
                    "LOCALAPPDATA",
                    "USERPROFILE",
                    "HOME",
                    "ProgramFiles",
                    "ProgramFiles(x86)",
                )
                if k in os.environ
            }
            env.update(TMP=str(output), TEMP=str(output), TMPDIR=str(output))
            try:
                completed = await asyncio.to_thread(
                    subprocess.run,
                    ["node", str(ROOT / "scripts/c8_paid_page.mjs"), str(browser_config)],
                    cwd=ROOT,
                    env=env,
                    capture_output=True,
                    timeout=840,
                    check=False,
                )
                browser_status, stdout, stderr = (
                    completed.returncode,
                    completed.stdout,
                    completed.stderr,
                )
            except subprocess.TimeoutExpired as exc:
                browser_status, stdout, stderr = 124, exc.stdout or b"", exc.stderr or b""
            (output / "browser.log").write_text(
                scrub(stderr.decode("utf-8", errors="replace"), provider), encoding="utf-8"
            )
            for line in stdout.splitlines():
                row = scrub(json.loads(line), provider)
                evidence[row["id"]] = row
            save(output / "page-results.json", list(evidence.values()))
        finally:
            server.should_exit = True
            await task
    new_counts = await counts(c)
    after = c["store"].snapshot(c["tenant"])
    unchanged = after == before
    rows = (
        [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
        if ledger.exists()
        else []
    )
    outcomes = []
    for fixture in fixtures:
        for turn in fixture["turns"]:
            sid = turn["id"]
            outcome = {
                "scenario": fixture["case"],
                "expected": turn,
                **evidence.get(sid, {"id": sid, "result": "not_run"}),
                "accounting": accounting(rows, sid),
                "quote_auxiliary_requests": int((sid, "quote") in flow.seen),
            }
            if turn.get("quantity_from"):
                outcome["quantity_provenance"] = cross_turn.get(sid)
                if outcome["result"] == "passed" and not cross_turn.get(sid, {}).get(
                    "model_returned_history_literal"
                ):
                    outcome.update(result="failed", failed_at="quantity_provenance")
            outcomes.append(outcome)
    save(
        output / "results.json",
        {
            "mode": "paid" if paid else "transport_double",
            "browser_exit": browser_status,
            "supplier_business_state_unchanged": unchanged,
            "before": old_counts,
            "after": new_counts,
            "orders_before_after": [len(s["orders"]) for s in (before, after)],
            "seats_before_after": [len(s["seats"]) for s in (before, after)],
            "balance_cents_before_after": [s["balance_cents"] for s in (before, after)],
            "guard_blocks": flow.blocks,
            "provider_invoice_usd": None,
            "turns": outcomes,
        },
    )
    assert browser_status == 0 and not flow.blocks, (browser_status, flow.blocks)
    assert unchanged and all(
        new_counts[k] == old_counts[k] == 0 for k in ("approvals", "confirmations", "submissions")
    )
    assert new_counts["business_ledger_entries"] == old_counts["business_ledger_entries"] == 0
    assert not after["orders"] and not after["seats"]
    assert [o["id"] for o in outcomes if o["result"] != "passed"] == [], (
        "See sanitized results.json"
    )
    assert new_counts["proposals"] - old_counts["proposals"] == 3
