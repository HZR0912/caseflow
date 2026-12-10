"""Validate exact evidence keys and reject credential-like values before writing."""

import json
import re
from hashlib import sha256

ID = re.compile(r"[a-zA-Z0-9_:/.-]{1,175}\Z")
SECRET = re.compile(
    r"(?i)bearer\s+|(?:sk-(?:proj-)?|pk_live_|gh[pousr]_|github_pat_|xox[baprs]-|"
    r"akia|asia|eyJhbGci|gAAAAAB)[A-Za-z0-9_\-]{8,}|://[^\s/]+:[^\s/]+@"
)
DEV_TEXT = object()


def digest(value):
    return sha256(value.encode()).hexdigest() if isinstance(value, str) else None


def validate(value, spec):
    if spec is DEV_TEXT:
        assert value is None or (
            type(value) is str and len(value) <= 700 and not SECRET.search(value)
        ), "Unsafe replay text"
    elif spec is None:
        assert (
            value is None
            or type(value) in (bool, int)
            or (type(value) is str and ID.fullmatch(value) and not SECRET.search(value))
        ), "Non-whitelisted evidence value"
    elif isinstance(spec, frozenset):
        assert value is None or (type(value) is str and value in spec), (
            "Non-whitelisted evidence value"
        )
    elif isinstance(spec, tuple):
        if value is not None:
            assert type(value) is dict, "Expected evidence object"
            match = next((shape for shape in spec if value.keys() == shape.keys()), None)
            assert match is not None, "Evidence keys differ"
            validate(value, match)
    elif isinstance(spec, list):
        assert type(value) is list, "Expected evidence list"
        for item in value:
            validate(item, spec[0])
    elif value is not None:
        assert type(value) is dict and value.keys() == spec.keys(), "Evidence keys differ"
        for key, child in spec.items():
            validate(value[key], child)


def fields(names):
    return dict.fromkeys(names.split())


FACT = {**fields("item quantity"), "people": [None]}
FORM = {"purpose_sha256": None, "lines": [FACT]}
RESULT = fields(
    "mode status reason detail decision model_calls tool_calls "
    "total_cents budget_cents excess_cents"
)
INQUIRY = {
    "topic": frozenset({"directory_price", "policy", "reusable_license"}),
    "status": frozenset({"found", "empty", "incomplete", "unavailable", "denied", "forbidden"}),
    "next_action": frozenset({"ask", "none"}),
}
CALL = {
    **fields("method path status"),
    "result": (
        RESULT,
        {**RESULT, "action": frozenset({"inquiry", "reply", "routing"}), "inquiry": INQUIRY},
    ),
}
ORDER = fields("id item quantity cents")
REQUEST = {**fields("id status gate cents purpose_sha256"), "lines": [FACT]}
DB = {
    **fields("balance_cents ledger_cents purchases seats receipts quotes supplier_sha256"),
    "orders": [ORDER],
    "delivered_people": [None],
    "requests": [REQUEST],
    "tables": [None],
}
REPLAY = {"case": None, "steps": [{"input": DEV_TEXT, "asked": DEV_TEXT, "prompts": [DEV_TEXT]}]}
UI = {
    **fields("sid request bundle proposal can_submit entry errors external purpose_sha256"),
    "lines": [FACT],
    "signals": [None],
    "prompts_sha256": [None],
    "text_sha256": None,
}
EVIDENCE = {
    **fields("case actor flow result failure"),
    "rounds": [
        {
            **fields("op input_sha256 asked_sha256 ok"),
            "network": [CALL],
            "ui": UI,
            "before": DB,
            "after": DB,
            "requirement": FORM,
            "workspace": FORM,
            "conversation_version": None,
            "workspace_version": None,
        }
    ],
}


CANARY_CAPABILITIES = fields("responses expected_aborts unexpected_status_zero")
CANARY_EVIDENCE = {
    **EVIDENCE,
    "rounds": [
        {
            **EVIDENCE["rounds"][0],
            "capabilities": CANARY_CAPABILITIES,
            "ui": {**UI, "budget_cents": None},
            "requirement": {**FORM, "budget_cents": None},
            "workspace": {**FORM, "budget_cents": None},
        }
    ],
}


def expected_capability_abort(call, phase):
    return (
        call["path"] == "/v1/workspace/capabilities"
        and call["status"] == 0
        and call["method"] == "GET"
        and phase in {"role-switch", "reload", "teardown"}
        and call.get("lifecycle") == phase
        and call.get("aborted") is True
        and call.get("error") == "net::ERR_ABORTED"
    )


def capability_counts(calls, *, phase):
    counts = dict.fromkeys(CANARY_CAPABILITIES, 0)
    for call in calls:
        if call["path"] != "/v1/workspace/capabilities":
            continue
        if call["status"] != 0:
            counts["responses"] += 1
        elif expected_capability_abort(call, phase):
            counts["expected_aborts"] += 1
        else:
            counts["unexpected_status_zero"] += 1
    return counts


def inquiry_answer(call, *, compound_denial=False):
    result = call.get("result") or {}
    status = call.get("status")
    if call.get("method") != "POST" or type(status) is not int or not 200 <= status < 300:
        return None
    answer = result.get("inquiry") or {}
    if call["path"] == "/v1/assistant/procurement-intake":
        denied_with_policy = (
            compound_denial
            and result.get("status") == "forbidden"
            and answer.get("topic") == "policy"
        )
        if not denied_with_policy and (
            result.get("action") != "inquiry" or result.get("status") != "not_handled"
        ):
            return None
    elif call["path"] == "/v1/assistant/inquiries":
        if result.get("status") != answer.get("status"):
            return None
    else:
        return None
    return answer or None


def read_only_turn(turn):
    ui = turn.get("ui")
    return (
        isinstance(ui, dict)
        and {"sid", "request", "can_submit", "proposal", "lines"} <= ui.keys()
        and not any(ui[key] for key in ("sid", "request", "can_submit", "proposal", "lines"))
        and read_only_backend(turn)
    )


def read_only_backend(turn):
    before, after = turn.get("before"), turn.get("after")
    if (
        not all(isinstance(value, dict) for value in (before, after))
        or any(turn.get(key) is not None for key in ("workspace", "requirement"))
        or any(not DB.keys() <= state.keys() for state in (before, after))
        or any(type(state["quotes"]) is not int for state in (before, after))
        or any(
            not isinstance(state["tables"], list)
            or any(not isinstance(value, str) for value in state["tables"])
            for state in (before, after)
        )
    ):
        return False

    def business_tables(state):
        # A read-only inquiry can still reserve model budget.
        return [v for v in state["tables"] if not v.startswith("assistant_model_budgets:")]

    return (
        {v.split(":", 1)[0] for v in before["tables"]}
        >= {"memory_sessions", "assistant_turns", "assistant_proposals"}
        and business_tables(before) == business_tables(after)
        and all(before[key] == after[key] for key in DB if key != "tables")
    )


def write(path, data, schema=EVIDENCE):
    assert type(data) is dict
    validate(data, schema)
    encoded = json.dumps(data, ensure_ascii=False, indent=2)
    assert not SECRET.search(encoded), "Credential pattern in evidence"
    path.write_text(encoded + "\n", encoding="utf-8")
