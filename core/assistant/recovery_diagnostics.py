"""Controlled recovery rejection metadata; never serialize exception text or source values."""

import re

import httpx

from core.errors import ApprovalError


def observation_summary(observations):
    """Even malformed saved evidence can only expose controlled handles and counts."""

    def ref(value):
        return (
            value
            if isinstance(value, str)
            and re.fullmatch(r"e[0-9]+(?:\.[0-9]+)?", value[:30])
            and len(value) <= 30
            else None
        )

    result = []
    for observation in observations:
        value = observation if isinstance(observation, dict) else {}
        query = value.get("query") if isinstance(value.get("query"), dict) else {}
        tool = value.get("tool")
        result.append(
            {
                "ref": ref(value.get("ref")),
                "tool": tool
                if isinstance(tool, str)
                and tool
                in {
                    "people",
                    "policies",
                    "catalog",
                    "requests",
                    "templates",
                    "licenses",
                    "assets",
                    "request_status",
                    "receipts",
                    "quote",
                }
                else None,
                "target_ref": ref(query.get("ref")),
                "complete": value.get("complete") if type(value.get("complete")) is bool else None,
                "item_count": len(value["items"]) if isinstance(value.get("items"), list) else 0,
            }
        )
    return result


def recovery_diagnostic(exc, progress, elapsed):
    classification = "unclassified_rejection"
    status = getattr(exc, "status", getattr(exc, "status_code", None))
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        classification = "timeout"
    elif (
        isinstance(exc, ApprovalError)
        and isinstance(exc.detail, str)
        and exc.detail
        in {
            "assistant_evidence_expired",
            "assistant_evidence_changed",
            "assistant_catalog_changed",
            "assistant_version_conflict_reload_required",
        }
    ):
        classification = exc.detail.removeprefix("assistant_")
    elif status in (401, 403, 404, 410):
        classification = "source_unreadable"
    elif isinstance(exc, httpx.HTTPError) or (isinstance(status, int) and status >= 500):
        classification = "source_unavailable"
    elif isinstance(exc, (ValueError, TypeError, KeyError)):
        classification = "invalid_evidence"
    return {
        "classification": classification,
        "stage": progress["stage"],
        "observation_index": progress.get("observation_index"),
        "tool": progress.get("tool"),
        "completed_observations": progress.get("completed_observations", 0),
        "elapsed_ms": round(elapsed * 1000),
    }
