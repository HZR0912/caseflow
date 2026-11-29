"""Explicit server-side model double; all business queries use original services."""

import os


def evidence_model(context):
    mode = os.environ["CASEFLOW_D3_MODE"]
    obs = context["observations"]
    if mode == "incomplete":
        if not obs:
            return {"intent": "offboarding", "queries": [{"tool": "people"}]}
        return {
            "intent": "offboarding",
            "facts": [
                {
                    "field": "person",
                    "source": obs[0]["items"][0]["ref"],
                    "source_field": "person_id",
                }
            ],
            "candidate": {"action": "prepare_offboarding", "evidence": [obs[0]["items"][0]["ref"]]},
        }
    if not obs:
        return {"intent": "procurement", "queries": [{"tool": "catalog"}]}
    products = {i["data"]["item_id"]: i for i in obs[0]["items"]}
    if len(obs) == 1:
        return {
            "intent": "procurement",
            "queries": [{"tool": "quote", "ref": products["ci-seat"]["ref"], "quantity": 2}],
        }
    product = products["design-seat" if mode == "quote_mismatch" else "ci-seat"]
    quote = obs[1]["items"][0]
    return {
        "intent": "procurement",
        "facts": [
            {"field": "item", "source": product["ref"], "source_field": "item_id"},
            {"field": "quoted_total_cents", "source": quote["ref"], "source_field": "total_cents"},
        ],
        "candidate": {"action": "prepare_procurement", "evidence": [product["ref"], quote["ref"]]},
    }
