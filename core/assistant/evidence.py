"""Safe, bounded evidence diagnostics: never store source values or model prose."""

import re

from core.errors import ApprovalError

SCHEMA_VERSION = "d3-evidence-v2"
FACT_SOURCES = {
    "person": ("person", "person_id"),
    "item": ("item", "item_id"),
    "source_license": ("license", "order_id"),
    "quoted_total_cents": ("quote", "total_cents"),
    "target_role": ("template", "job_role"),
    "start_date": ("person", "employment_start"),
    "end_date": ("person", "employment_end"),
}
SOURCE_FIELDS = {v[1] for v in FACT_SOURCES.values()} | {
    "quantity",
    "purpose",
    "start_date",
    "end_date",
}
KINDS = {v[0] for v in FACT_SOURCES.values()}


class EvidenceError(ApprovalError):
    def __init__(
        self,
        reason,
        *,
        path,
        field=None,
        source=None,
        kind=None,
        expected="related_evidence",
        actual="mismatch",
        source_field=None,
    ):
        super().__init__(422, reason)
        self.diagnostic = {
            "schema_version": SCHEMA_VERSION,
            "path": path,
            "field": field if field in FACT_SOURCES or field in SOURCE_FIELDS else None,
            "source": source
            if isinstance(source, str) and re.fullmatch(r"user|e[0-9]+(?:\.[0-9]+)?", source)
            else None,
            "source_kind": kind if kind in KINDS else "unknown",
            "source_field": source_field if source_field in SOURCE_FIELDS else "unrecognized",
            "expected_relation": expected,
            "actual_relation": actual,
        }


def person_resolved(item, parent, user):
    selected = user.get("facts", {}).get("selected_person_id")
    if selected is not None:
        return selected == item["data"]["person_id"]
    if not parent or not parent.get("complete", False):
        return False
    return len({p["data"]["person_id"] for p in parent["items"] if p["kind"] == "person"}) == 1
