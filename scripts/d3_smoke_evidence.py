"""Bounded synthetic-business smoke evidence, saved before acceptance assertions."""

import json
import os
from pathlib import Path


def artifact(case, result, before, after, approval_requests):
    payload = result.get("result") or {}
    candidate = (payload.get("decision") or {}).get("candidate") or {}
    last = (payload.get("model_responses") or [{}])[-1]
    return {
        "case": case,
        "mode": result["mode"],
        "status": result["status"],
        "provider": result["provider"],
        "model": result["model"],
        "usage": result["usage"],
        "reason": payload.get("reason"),
        "diagnostic": payload.get("diagnostic"),
        "recovery_diagnostic": payload.get("recovery_diagnostic"),
        "observations": [
            {
                "ref": o["ref"],
                "tool": o["tool"],
                "target_ref": o.get("query", {}).get("ref"),
                "complete": o["complete"],
                "item_count": len(o["items"]),
            }
            for o in payload.get("observations", [])
        ]
        or payload.get("observation_summary", []),
        "model_responses": payload.get("model_responses", []),
        "model_next_step": {
            "action": last.get("candidate_action", candidate.get("action")),
            "evidence": last.get("evidence", candidate.get("evidence")),
        },
        "server_verdict": {
            "mode": result["mode"],
            "status": result["status"],
            "reason": payload.get("reason"),
            "decision_accepted": payload.get("decision") is not None,
            "candidate_executable": candidate.get("executable"),
            "requires_explicit_proposal_confirmation": candidate.get(
                "requires_explicit_proposal_confirmation"
            ),
        },
        "business_snapshot_unchanged": before == after,
        "business_fields_unchanged": {
            k: before.get(k) == after.get(k) for k in before.keys() | after.keys()
        },
        "approval_requests_in_tenant": approval_requests,
    }


def save_artifact(evidence, directory=None):
    target = directory or os.environ.get("CASEFLOW_D3_EVIDENCE_DIR")
    if target:
        root = Path(target)
        root.mkdir(parents=True, exist_ok=True)
        # One immutable file per case in the approved batch; never overwrite old evidence.
        with (root / (evidence["case"] + ".json")).open("x", encoding="utf-8") as handle:
            json.dump(evidence, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
    print(json.dumps(evidence, ensure_ascii=False), flush=True)
