import json

from core.assistant import procurement_draft


def test_sync_only_materially_changed_lines_and_never_grants_topup():
    legacy = {"item_id": "ci-seat", "quantity": 2, "topup": "fill"}
    procurement_draft.sync_saved_lines(legacy, {"lines": []})
    assert legacy == {"item_id": "ci-seat", "quantity": 2, "topup": "fill"}

    previous = [
        {
            "item_id": "ci-seat",
            "quantity": 2,
            "assignee_ids": ["emp"],
            "reuse": "preferred",
            "topup": "fixed",
            "topup_limit": 1,
        },
        {
            "item_id": "design-seat",
            "quantity": 2,
            "assignee_ids": ["emp"],
            "reuse": "required",
            "topup": "fill",
            "topup_limit": None,
        },
    ]
    state = {"lines": previous, "item_id": "ci-seat", "quantity": 2}
    raw = {
        "lines": [
            {"item_id": "ci-seat", "quantity": 2, "assignee_ids": ["emp"], "reuse": True},
            {"item_id": "design-seat", "quantity": 3, "assignee_ids": ["emp"]},
            {"item_id": "sandbox-seat", "quantity": 1, "assignee_ids": ["emp"], "reuse": True},
        ],
        "purpose": "a new purpose",
    }
    saved = procurement_draft.save(state, json.dumps(raw))
    procurement_draft.sync_saved_lines(state, saved)
    assert state["lines"] == [
        previous[0],
        {**previous[1], "quantity": 3, "topup": "none", "topup_limit": None},
        {"item_id": "sandbox-seat", "quantity": 1, "assignee_ids": ["emp"], "reuse": "preferred"},
    ]
    assert state["item_id"] == "ci-seat" and state["quantity"] == 2


def test_initial_roster_and_purpose_keep_authorization_but_replacing_roster_revokes_it():
    line = {"item_id": "ci-seat", "quantity": 2, "assignee_ids": []}
    state = {"lines": [{**line, "reuse": "preferred", "topup": "fixed", "topup_limit": 1}]}
    for people, limit in ((["emp", "peer"], 1), (["emp", "lead"], None)):
        saved = procurement_draft.save(
            state,
            json.dumps(
                {
                    "lines": [{**line, "assignee_ids": people, "reuse": True}],
                    "purpose": "Updated",
                }
            ),
        )
        procurement_draft.sync_saved_lines(state, saved)
        assert state["lines"][0]["assignee_ids"] == people
        assert state["lines"][0]["topup_limit"] == limit
