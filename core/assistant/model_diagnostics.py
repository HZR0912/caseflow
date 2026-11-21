"""Response metadata only: no response excerpts, provider errors or reasoning text."""

import json

from core.assistant.evidence import SCHEMA_VERSION

FINISH_REASONS = {
    "stop",
    "length",
    "content_filter",
    "tool_calls",
    "function_call",
    "insufficient_system_resource",
}
SAFE_PATHS = {
    "facts",
    "field",
    "source",
    "source_field",
    "candidate",
    "lines",
    "item",
    "quantity",
    "quote",
    "people",
    "licenses",
    "queries",
    "tool",
    "ref",
    "intent",
    "questions",
    "evidence",
}


def response_metadata(content, finish_reason=None, response_bytes=None):
    kind = (
        "text"
        if isinstance(content, str)
        else "null"
        if content is None
        else "object"
        if isinstance(content, dict)
        else "array"
        if isinstance(content, list)
        else "boolean"
        if isinstance(content, bool)
        else "number"
        if isinstance(content, (int, float))
        else "unknown"
    )
    return {
        "finish_reason": finish_reason
        if isinstance(finish_reason, str) and finish_reason in FINISH_REASONS
        else "missing"
        if finish_reason is None
        else "unknown",
        "content_type": kind,
        "content_chars": len(content) if isinstance(content, str) else None,
        "content_utf8_bytes": len(content.encode("utf-8")) if isinstance(content, str) else None,
        "response_bytes": response_bytes,
    }


def json_position(content):
    # Diagnostic parse only after strict validation failed; never repair or extract JSON.
    try:
        json.loads(content)
    except json.JSONDecodeError as exc:
        return {"offset": exc.pos, "line": exc.lineno, "column": exc.colno}
    except (UnicodeDecodeError, TypeError, ValueError):
        pass
    return None


def protocol_diagnostic(reply, error):
    issue = error.errors(include_input=False, include_context=False)[0]
    rule = None
    if issue["type"] == "value_error" and not issue["loc"]:
        context = error.errors(include_input=False, include_context=True)[0].get("ctx", {})
        cause = context.get("error")
        if isinstance(cause, ValueError) and str(cause) in {
            "query_step_cannot_claim_unobserved_conclusions",
            "next_step_required",
        }:
            rule = str(cause)
    return {
        "schema_version": SCHEMA_VERSION,
        "path": [
            part if type(part) is int or part in SAFE_PATHS else "unknown_field"
            for part in issue["loc"][:8]
        ],
        "expected_relation": "strict_schema",
        "actual_relation": issue["type"],
        "classification": "model_json_invalid"
        if issue["type"] == "json_invalid"
        else "model_schema_invalid",
        **({"rule": rule} if rule else {}),
        **response_metadata(reply.content, reply.finish_reason, reply.response_bytes),
        "parse_position": json_position(reply.content) if issue["type"] == "json_invalid" else None,
    }


class ModelResponseError(ValueError):
    def __init__(self, classification, metadata, position=None):
        super().__init__(classification)
        self.diagnostic = {
            "schema_version": SCHEMA_VERSION,
            "path": [],
            "expected_relation": "provider_response_envelope",
            "actual_relation": classification,
            "classification": classification,
            **metadata,
            "parse_position": position,
        }
