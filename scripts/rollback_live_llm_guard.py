"""Acceptance-only egress guard and deterministic evidence contract.

Launch with `python -m scripts.rollback_live_llm_guard api PORT`. The provider
must be explicitly authorized, with independently verified price bounds or a
provider-side hard cap. This module never loads credentials from disk itself.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal, InvalidOperation
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from core.errors import ApprovalError

from scripts import procurement_v2_live_budget as budget
from scripts.model_smoke_budget import locked

TRACE_ENV = "CASEFLOW_LIVE_LLM_TRACE_FILE"
APPROVAL_ENV = "CASEFLOW_ROLLBACK_LIVE_LLM_APPROVED"
HOST_ENV = "CASEFLOW_LIVE_LLM_ENDPOINT_HOST"
HARD_CAP_ENV = "CASEFLOW_LIVE_LLM_PROVIDER_HARD_CAP_ATTESTED"
PRICE_ENV = "CASEFLOW_LIVE_LLM_PRICE_BOUND_ATTESTED"
PROVIDER_FILE_ENV = "CASEFLOW_LIVE_LLM_PROVIDER_FILE"
PROXY_TOKEN_ENV = "CASEFLOW_LIVE_LLM_PROXY_TOKEN"
PROXY_READY_ENV = "CASEFLOW_LIVE_LLM_PROXY_READY"
HTTP_FIELDS = (
    "call_id",
    "parent_trace",
    "process_role",
    "touchpoint",
    "attempt",
    "reservation_seq",
    "endpoint_host",
    "requested_model",
    "response_model",
    "status",
    "elapsed_ms",
    "finish_reason",
    "input_tokens",
    "output_tokens",
    "usage_known",
    "reserved_usd",
)
DECISION_FIELDS = (
    "parent_trace",
    "process_role",
    "touchpoint",
    "decision_source",
    "model_call_id",
    "schema",
    "protocol",
    "selected_branch",
    "fallback_reason",
)
TOUCHPOINTS = {
    "procurement_intake",
    "procurement_turn",
    "procurement_investigation",
    "submitted_aftercare",
    "followup_explain",
    "configured_model",
    "routing",
    "investigation",
    "unscoped",
    "tester",
}
MODEL_TOUCHPOINTS = {
    "ConfiguredModel": "configured_model",
    "ProcurementInterpreterModel": "procurement_turn",
    "RoutingModel": "routing",
    "FollowupModel": "followup_explain",
    "AftercareIntentModel": "submitted_aftercare",
}
FINISH = {"stop", "length", "tool_calls", "content_filter", "function_call"}
_ID = re.compile(r"[0-9a-f]{32}\Z")
_HOST = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\Z")
_LABEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,79}\Z")
_RUNTIME_ENV = {
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "HOME",
    "USERPROFILE",
    "LOCALAPPDATA",
    "APPDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMDATA",
    "LD_LIBRARY_PATH",
}


def runtime_environment(source=None):
    """Allowlist platform/runtime variables; never inherit arbitrary settings or tokens."""
    source = os.environ if source is None else source
    return {k.upper(): v for k, v in source.items() if k.upper() in _RUNTIME_ENV} | {
        "PYTHONUTF8": "1",
        "NO_PROXY": "127.0.0.1,localhost,::1",
    }


def _opaque(value):
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


def _amount(value):
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0:
        raise ValueError
    return amount


def _tokens(value):
    return type(value) is int and 0 <= value <= 1_000_000


def _invalid_constant(_):
    raise ValueError


def _strict(value):
    return json.loads(value, parse_constant=_invalid_constant)


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _trace_module():
    try:
        return importlib.import_module("core.assistant.model_trace")
    except ModuleNotFoundError as exc:
        if exc.name != "core.assistant.model_trace":
            raise
        return None


def _validated_provider(raw, host, *, hard_cap=False, price_attested=False):
    # Validate the exact, single destination before importing app Settings.
    try:
        [provider] = _strict(raw)
        endpoint = urlsplit(provider["base_url"])
        model, key = provider["model"], provider["api_key"]
        incoming = _amount(provider["input_usd_per_million"])
        outgoing = _amount(provider["output_usd_per_million"])
        if (
            not _HOST.fullmatch(host or "")
            or endpoint.hostname != host
            or endpoint.scheme != "https"
            or endpoint.port not in {None, 443}
            or endpoint.username is not None
            or endpoint.password is not None
            or endpoint.query
            or endpoint.fragment
            or not _LABEL.fullmatch(model)
            or not isinstance(key, str)
            or not key
            or not key.isascii()
            or any(not 32 < ord(char) < 127 for char in key)
            or key in model
            or key in host
            or not (hard_cap or (price_attested and incoming > 0 and outgoing > 0))
        ):
            raise ValueError
        return host, endpoint.path.rstrip("/") + "/chat/completions", model, key, incoming, outgoing
    except (ValueError, TypeError, KeyError, InvalidOperation):
        raise ApprovalError(409, "live_backend_endpoint_or_price_not_authorized") from None


class LiveGuard:
    def __init__(self, provider, trace_file, *, role):
        if role not in {"api", "tester"}:
            raise ValueError("invalid live process role")
        self.host, self.path, self.model, self._secret, self.in_rate, self.out_rate = provider
        self.role = role
        self.file = Path(trace_file).resolve()
        if self.file.suffix != ".jsonl" or self.file.with_suffix(
            ".lock"
        ) == budget.ROLLBACK_LIVE_PATH.with_suffix(".lock"):
            raise ValueError("invalid live trace file")
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self._attempts = {}
        self._lock = Lock()
        self._model = ContextVar("live_guard_model", default=None)
        self.trace = _trace_module()
        self.callback = self.decision

    def _write(self, event):
        data = json.dumps(event, ensure_ascii=True, separators=(",", ":"))
        # Last line of defence even for misconfigured labels or malicious provider echoes.
        if self._secret in data:
            raise ApprovalError(409, "live_trace_credentials_detected")
        with locked(self.file), self.file.open("a", encoding="utf-8") as f:
            f.write(data + "\n")
            f.flush()
            os.fsync(f.fileno())

    def decision(self, event):
        row = {k: event.get(k) for k in DECISION_FIELDS}
        row["process_role"] = self.role
        row["parent_trace"] = _opaque(row["parent_trace"])
        row["model_call_id"] = _opaque(row["model_call_id"])
        row["touchpoint"] = row["touchpoint"] if row["touchpoint"] in TOUCHPOINTS else "unscoped"
        row["decision_source"] = (
            row["decision_source"]
            if row["decision_source"] in {"model", "rules", "fallback", "discarded"}
            else "unknown"
        )
        # Only static application protocol vocabulary is eligible for evidence. Keep
        # model/user-provided fallback text or arbitrary labels out of the artifact.
        for field in ("schema", "protocol", "selected_branch", "fallback_reason"):
            value = row[field]
            row[field] = value if isinstance(value, str) and value in _DECISION_LABELS else None
        self._write(row)

    @contextmanager
    def install(self, *, offline=False):
        """Patch process-local HTTP egress. Offline mode is code-only, never an env switch."""
        from core.assistant.model import ConfiguredModel

        complete = ConfiguredModel.complete
        send = httpx.AsyncClient.send
        if getattr(send, "_caseflow_guarded", False):
            raise RuntimeError("live guard already installed")

        async def guarded_complete(instance, context):
            kind = MODEL_TOUCHPOINTS.get(type(instance).__name__, "configured_model")
            token = self._model.set(kind)
            try:
                return await complete(instance, context)
            finally:
                self._model.reset(token)

        async def guarded_send(client, request, **kwargs):
            scope = self.trace.current_outbound() if self.trace else None
            url = request.url
            configured = self._model.get()
            if not (configured or url.host == self.host or "chat/completions" in url.path.lower()):
                return await send(client, request, **kwargs)
            parent = _opaque(scope.parent_trace) if scope else None
            kind = scope.touchpoint if scope else (configured or "unscoped")
            if kind not in TOUCHPOINTS:
                kind = "unscoped"
            call_id = uuid4().hex
            if scope:
                scope.record_call(call_id)
            with self._lock:
                key = parent or call_id
                attempt = self._attempts.get(key, 0) + 1
                self._attempts[key] = attempt
            row = dict.fromkeys(HTTP_FIELDS)
            row.update(
                call_id=call_id,
                parent_trace=parent,
                touchpoint=kind,
                attempt=attempt,
                process_role=self.role,
                status="blocked",
                usage_known=False,
            )
            started = time.monotonic()
            try:
                transport = client._transport_for_url(url)
                if (
                    request.method != "POST"
                    or url.scheme != "https"
                    or url.host != self.host
                    or url.port not in {None, 443}
                    or url.path != self.path
                    or url.query
                    or url.username
                    or url.password
                    or url.fragment
                    or kwargs.get("stream", False)
                    or request.headers.get("authorization") != "Bearer " + self._secret
                    or not (
                        (offline and type(transport) is httpx.MockTransport)
                        or (
                            type(transport) is httpx.AsyncHTTPTransport
                            and getattr(transport._pool, "_retries", None) == 0
                            and type(transport._pool).__name__ == "AsyncConnectionPool"
                        )
                    )
                ):
                    raise ApprovalError(409, "live_backend_transport_not_authorized")
                row.update(endpoint_host=self.host, requested_model=self.model)
                try:
                    wire = request.content
                    body = _strict(wire)
                    response_format = body.get("response_format")
                    require_json = isinstance(response_format, dict) and response_format.get(
                        "type"
                    ) in ("json_object", "json_schema")
                    output = body["max_tokens"]
                    if (
                        not _tokens(output)
                        or output == 0
                        or len(wire) > 256_000
                        or body["model"] != self.model
                        or type(body.get("stream", False)) is not bool
                        or (body.get("stream", False) and self.role != "tester")
                    ):
                        raise ValueError
                    amount = (
                        (len(wire) + 1024) * self.in_rate + output * self.out_rate
                    ) / 1_000_000
                except (ValueError, TypeError, KeyError, httpx.RequestNotRead, RecursionError):
                    raise ApprovalError(409, "live_backend_envelope_not_authorized") from None
                saved = budget.reserve_live_call(budget.ROLLBACK_LIVE_PATH, amount, label=call_id)
                row.update(
                    reservation_seq=saved["calls"],
                    reserved_usd=saved["reservations"][-1]["usd"],
                    status="interrupted",
                )
                kwargs["follow_redirects"] = False
                try:
                    response = await send(client, request, **kwargs)
                except httpx.TimeoutException:
                    row["status"] = "timeout"
                    raise
                except httpx.HTTPError:
                    row["status"] = "transport_error"
                    raise
                row["status"] = response.status_code
                self._response(row, response, require_json=require_json)
                return response
            finally:
                row["elapsed_ms"] = round((time.monotonic() - started) * 1000)
                self._write(row)

        guarded_send._caseflow_guarded = True
        ConfiguredModel.complete = guarded_complete
        httpx.AsyncClient.send = guarded_send
        register = getattr(self.trace, "register_observer", None)
        try:
            if register:
                register(self.callback)
            yield self
        finally:
            if register:
                register(None)
            httpx.AsyncClient.send = send
            ConfiguredModel.complete = complete

    def _response(self, row, response, *, require_json):
        if response.status_code != 200 or len(response.content) > 64_000:
            return
        try:
            data = json.loads(
                response.content, object_pairs_hook=_unique_pairs, parse_constant=_invalid_constant
            )
            choice = data["choices"][0]
            finish = choice.get("finish_reason")
            message = choice["message"]
            usage = data.get("usage") or {}
            incoming, outgoing = usage.get("prompt_tokens"), usage.get("completion_tokens")
            # Search rounds may stop without text; structured rounds must return an object.
            if finish == "stop":
                content = message["content"]
                if content is not None and not isinstance(content, str):
                    return
                if require_json and (
                    content is None
                    or not isinstance(
                        json.loads(
                            content,
                            object_pairs_hook=_unique_pairs,
                            parse_constant=_invalid_constant,
                        ),
                        dict,
                    )
                ):
                    return
            if finish == "tool_calls" and not message.get("tool_calls"):
                return
        except (ValueError, IndexError, KeyError, TypeError, AttributeError, RecursionError):
            return
        row["response_model"] = self.model if data.get("model") == self.model else None
        row["finish_reason"] = finish if isinstance(finish, str) and finish in FINISH else None
        if _tokens(incoming) and _tokens(outgoing) and incoming > 0:
            row.update(input_tokens=incoming, output_tokens=outgoing, usage_known=True)


_DECISION_LABELS = frozenset(
    {
        "TurnProposal",
        "TurnProposalV2",
        "AftercareIntent",
        "FollowupDecision",
        "Decision",
        "Routing",
        "turn_proposal_v2",
        "aftercare_intent_v1",
        "followup_explanation_v1",
        "decision_v1",
        "turn_proposal.v2",
        "aftercare_intent.v1",
        "followup_explanation.v1",
        "investigation_emit.v1",
        "followup.v1",
        "decision.v1",
        "routing.v1",
        "provider_failure",
        "incomplete_finish",
        "usage_unverifiable",
        "strict_schema",
        "unknown_intent",
        "business_guard",
        "cached_intake",
        "deterministic",
        "interpreted",
        "model_result",
        "clarification",
        "ambiguous",
        "negated",
        "validated",
        "grounded",
        "json_object",
        "json_schema",
        "rules",
        "intake",
        "ready",
        "clarify",
        "item",
        "purpose",
        "proposal",
        "emit",
        "emit_proposal",
        "followup",
        "followup_explain",
        "rebind",
        "refund",
        "seat_rebind",
        "seat_refund",
        "unknown",
        "version_changed",
        "concurrent_change",
        "provider_error",
        "invalid_model_response",
        "invalid_tool_batch",
        "invalid_turn_proposal",
        "condition_not_verified",
        "investigation_not_validated",
        "unverified_item",
        "unverified_line",
        "unverified_evidence",
        "unverified_policy_citation",
        "inquiry_not_verified",
        "unverified_edit_intent",
        "unverified_quantity",
        "unverified_budget",
        "unverified_purpose",
        "unverified_assignment_mode",
        "write_not_allowed",
        "recipient_scope_blocked",
        "tool_unavailable",
        "unavailable",
        "model_unavailable",
        "model_rejected",
        "no_proposal",
        "stale",
        "replay",
        "model_budget_not_authorized",
        "live_budget_exhausted",
        "discarded",
        "fallback",
    }
)


def provider_from_dotenv(path):
    from dotenv import dotenv_values

    raw = dotenv_values(path, interpolate=False).get("PLANNING_PROVIDERS")
    # Loading only this setting avoids unrelated local secrets and ensures that
    # the legacy tester process never needs the operator's dotenv file.
    return raw or ""


def guard_from_environment(*, role="api"):
    env = os.environ
    if env.get(APPROVAL_ENV) != "yes":
        raise ApprovalError(409, "live_backend_approval_required")
    if not budget.ROLLBACK_LIVE_PATH.is_file():
        raise ApprovalError(409, "live_budget_ledger_required")
    return LiveGuard(
        _validated_provider(
            env.get("PLANNING_PROVIDERS", ""),
            env.get(HOST_ENV),
            hard_cap=env.get(HARD_CAP_ENV) == "yes",
            price_attested=env.get(PRICE_ENV) == "yes",
        ),
        env[TRACE_ENV],
        role=role,
    )


def verify_step_evidence(step_spec, trace_events, budget_before, budget_after):
    """Assert a frozen step's complete reservation/egress/adoption bijection.

    `trace_events` is the full trace slice between the ledger snapshots, not a
    prefiltered successful-call list. On success return only redacted evidence.
    """

    def require(ok, reason):
        if not ok:
            raise AssertionError(reason)

    expected = step_spec["expected_path"]
    parent = step_spec.get("parent_trace")
    require(expected in {"MODEL_REQUIRED", "RULE_REQUIRED", "REPLAY"}, "unknown_expected_path")
    require(
        budget_before["budget_id"] == budget_after["budget_id"] == budget.ROLLBACK_LIVE_BUDGET_ID,
        "wrong_budget",
    )
    first, last = budget_before["calls"], budget_after["calls"]
    prior, entries = budget_before["reservations"], budget_after["reservations"]
    require(
        0 <= first <= last <= budget.ROLLBACK_LIVE_MAX_CALLS
        and len(prior) == first
        and len(entries) == last
        and prior == entries[:first],
        "ledger_prefix_changed",
    )
    events = list(trace_events)
    sends = [e for e in events if "call_id" in e]
    decisions = [e for e in events if "decision_source" in e]
    require(len(sends) + len(decisions) == len(events), "unclassified_trace_event")
    require(
        all(set(e) <= set(HTTP_FIELDS) for e in sends)
        and all(set(e) <= set(DECISION_FIELDS) for e in decisions),
        "unexpected_trace_fields",
    )
    require(
        not any(
            e.get("decision_source") in {"fallback", "discarded", "unknown"} for e in decisions
        ),
        "invalid_or_unused_business_decision",
    )
    require(len(sends) == last - first, "egress_reservation_delta_mismatch")
    if expected != "MODEL_REQUIRED":
        require(
            not sends
            and not any(e.get("decision_source") == "model" for e in decisions)
            and _amount(budget_before["reserved_usd"]) == _amount(budget_after["reserved_usd"]),
            "unexpected_model_evidence",
        )
        return {"model_calls": 0, "adopted_call_id": None}
    require(_opaque(parent) and sends, "missing_correlated_model_egress")
    require(
        all(e.get("parent_trace") == parent and e.get("process_role") == "api" for e in events),
        "not_same_product_request",
    )
    require(all(type(e.get("reservation_seq")) is int for e in sends), "missing_reservation")
    sends.sort(key=lambda e: e["reservation_seq"])
    require(len({e["call_id"] for e in sends}) == len(sends), "duplicate_call_id")
    require([e.get("attempt") for e in sends] == list(range(1, len(sends) + 1)), "attempt_gap")
    total = _amount(budget_before["reserved_usd"])
    for seq, event in enumerate(sends, first + 1):
        entry = entries[seq - 1]
        require(
            _opaque(event["call_id"])
            and event["reservation_seq"] == entry.get("call") == seq
            and entry.get("label") == event["call_id"]
            and _amount(entry["usd"]) == _amount(event["reserved_usd"]) >= budget.MIN_USD,
            "reservation_correlation_mismatch",
        )
        total += _amount(entry["usd"])
        require(
            event.get("endpoint_host") == step_spec["endpoint_host"]
            and event.get("requested_model") == step_spec["requested_model"]
            and event.get("touchpoint") == step_spec["touchpoint"],
            "unexpected_egress_destination",
        )
        allowed_finish = {"stop"}
        if (
            step_spec.get("readonly_tool_evidence") is True
            and event["touchpoint"] == "procurement_investigation"
        ):
            allowed_finish.add("tool_calls")
        require(
            event.get("status") == 200
            and event.get("finish_reason") in allowed_finish
            and event.get("usage_known") is True
            and _tokens(event.get("input_tokens"))
            and event["input_tokens"] > 0
            and _tokens(event.get("output_tokens")),
            "invalid_model_response_evidence",
        )
    require(
        total == _amount(budget_after["reserved_usd"]) <= budget.ROLLBACK_LIVE_CAP_USD,
        "ledger_amount_mismatch",
    )
    adopted = [e for e in decisions if e.get("decision_source") == "model"]
    require(len(adopted) == 1, "missing_or_ambiguous_adoption")
    [decision] = adopted
    terminal = sends[-1]
    require(
        terminal.get("finish_reason") == "stop"
        and decision.get("model_call_id") == terminal["call_id"]
        and decision.get("touchpoint") == terminal["touchpoint"]
        and decision.get("protocol") in {"validated", "grounded"}
        and decision.get("schema")
        and decision.get("fallback_reason") is None,
        "terminal_model_result_not_adopted",
    )
    for key in ("schema", "selected_branch"):
        if key in step_spec:
            require(decision.get(key) == step_spec[key], "wrong_adopted_business_branch")
    return {"model_calls": len(sends), "adopted_call_id": terminal["call_id"]}


def read_trace(path):
    path = Path(path)
    if not path.exists():
        return []
    with locked(path):
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _pin_api_settings():
    # MCP builds its environment from the API process. Keep the provider in the
    # Settings object only, and do not let child processes inherit the raw JSON.
    from apps.api import settings as api_settings
    from pydantic import ValidationError
    from pydantic_settings import SettingsError

    assert not Path(".env").exists(), "guarded API must start from an env-free runtime directory"
    try:
        current = api_settings.Settings(_env_file=None)
    except (SettingsError, ValidationError):
        raise ApprovalError(409, "live_backend_settings_invalid") from None
    finally:
        os.environ.pop("PLANNING_PROVIDERS", None)
    api_settings.get_settings = lambda: current


def _tester_proxy(guard, port):
    import hmac
    from contextlib import nullcontext

    import uvicorn
    from fastapi import FastAPI, Request, Response

    from scripts.procurement_conversation_acceptance_services import bind_service_socket

    token = os.environ.pop(PROXY_TOKEN_ENV)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    async def proxy(request):
        if not hmac.compare_digest(request.headers.get("authorization", ""), "Bearer " + token):
            return Response(status_code=403)
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > 64_000:
                return Response(status_code=413)
        try:
            body = _strict(data)
            if (
                not isinstance(body, dict)
                or body.get("model") != guard.model
                or type(body.get("max_tokens")) is not int
                or not 1 <= body["max_tokens"] <= 350
                or not isinstance(body.get("messages"), list)
                or not 1 <= len(body["messages"]) <= 30
                or set(body)
                - {
                    "model",
                    "temperature",
                    "messages",
                    "stream",
                    "max_tokens",
                    "response_format",
                    "reasoning_effort",
                }
            ):
                return Response(status_code=422)
            with (
                (
                    guard.trace.observe(guard.callback, parent_trace=uuid4().hex)
                    if guard.trace
                    else nullcontext()
                ),
                guard.trace.outbound("tester") if guard.trace else nullcontext(),
            ):
                async with httpx.AsyncClient(trust_env=False, timeout=70) as client:
                    result = await client.post(
                        "https://" + guard.host + guard.path,
                        content=bytes(data),
                        headers={
                            "Authorization": "Bearer " + guard._secret,
                            "Content-Type": "application/json",
                            "Accept-Encoding": "identity",
                        },
                    )
        except (ValueError, RecursionError):
            return Response(status_code=422)
        except ApprovalError:
            return Response(status_code=429)
        except httpx.HTTPError:
            return Response(status_code=502)
        response = result.content
        if guard._secret.encode() in response or len(response) > 64_000:
            return Response(status_code=502)
        content_type = "text/event-stream" if body.get("stream") else "application/json"
        return Response(response, status_code=result.status_code, media_type=content_type)

    # Apply the concrete annotation before FastAPI inspects it; Request is a local import.
    proxy.__annotations__["request"] = Request
    app.post("/chat/completions")(proxy)
    with bind_service_socket(port, os.environ[PROXY_READY_ENV]) as sock:
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="warning"))
        server.run(sockets=[sock])


def main():
    import argparse
    import asyncio
    import sys

    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=["api", "acceptance-api", "tester-proxy"])
    parser.add_argument("port", type=int)
    args = parser.parse_args()
    if os.environ.get(APPROVAL_ENV) != "yes":
        raise SystemExit("explicit live approval required")
    if args.role != "api":
        os.environ["PLANNING_PROVIDERS"] = provider_from_dotenv(os.environ[PROVIDER_FILE_ENV])
    if args.role == "tester-proxy":
        guard = guard_from_environment(role="tester")
        os.environ.pop("PLANNING_PROVIDERS", None)
        with guard.install():
            _tester_proxy(guard, args.port)
        return
    with guard_from_environment().install():
        _pin_api_settings()
        if args.role == "acceptance-api":
            from scripts import procurement_conversation_acceptance_services as services

            sys.argv = [sys.argv[0], "api", str(args.port)]
            os.environ.pop("CASEFLOW_LIVE_BUDGET", None)
            services.main()
        else:
            factory = (
                asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
            )
            server = uvicorn.Server(
                uvicorn.Config(
                    "apps.api.main:app",
                    host="127.0.0.1",
                    port=args.port,
                    access_log=False,
                )
            )
            with asyncio.Runner(loop_factory=factory) as runner:
                runner.run(server.serve())


if __name__ == "__main__":
    main()
