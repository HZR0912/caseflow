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
CALL = {
    **fields("method path status"),
    "result": fields(
        "mode status reason detail decision model_calls tool_calls "
        "total_cents budget_cents excess_cents"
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


def write(path, data, schema=EVIDENCE):
    assert type(data) is dict
    validate(data, schema)
    encoded = json.dumps(data, ensure_ascii=False, indent=2)
    assert not SECRET.search(encoded), "Credential pattern in evidence"
    path.write_text(encoded + "\n", encoding="utf-8")
