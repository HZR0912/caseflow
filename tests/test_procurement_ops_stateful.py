"""Regression and stateful tests against the real procurement planner and reducer."""

from copy import deepcopy
from os import devnull

import pytest
from core.assistant.procurement_interpreter import (
    AddLineOp,
    AskInquiryOp,
    ConversationalOp,
    RemoveLineOp,
    RequestQuoteOp,
    RouteOtherBusinessOp,
    SetDraftMetaOp,
    TurnProposal,
    UpdateLineOp,
    WithdrawProcurementOp,
)
from core.assistant.procurement_ops import reduce_procurement_draft, sanitize_and_order_ops
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.configuration import set_hypothesis_home_dir
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)

_CATALOG = [{"item_id": "ci-seat"}, {"item_id": "design-seat"}]
_ASSIGNEES = {"Kim": ["emp"], "Sam": ["ops"], "Both": ["emp", "ops"]}


def _proposal(*ops):
    return TurnProposal(schema_version=2, ops=list(ops))


def _reduce(draft, *ops):
    return reduce_procurement_draft(draft, ops, catalog=_CATALOG, resolved_assignees_map=_ASSIGNEES)


def test_c02_append_unselected_line_keeps_existing_ci_quantity():
    draft = {"lines": [{"item_id": "ci-seat", "quantity": 4}]}
    result = _reduce(draft, AddLineOp(op="add_line", quantity=1))
    assert draft == {"lines": [{"item_id": "ci-seat", "quantity": 4}]}
    assert [
        (line["line_id"], line["item_id"], line["quantity"]) for line in result.draft["lines"]
    ] == [
        ("L1", "ci-seat", 4),
        ("L2", None, 1),
    ]
    assert (result.ask_type, result.pending_item_line_id) == ("item", "L2")
    selected = _reduce(
        result.draft, UpdateLineOp(op="update_line", target_line_id="L2", new_item_id="design-seat")
    )
    assert selected.pending_item_line_id is None
    assert selected.ask_type is None
    assert selected.draft["lines"][0]["quantity"] == 4


def test_g07_preferred_reuse_is_soft_and_updates_are_incremental():
    result = _reduce(
        {"intent": "start"},
        AddLineOp(
            op="add_line",
            item_id="design-seat",
            quantity=3,
            recipients=["Kim"],
            reuse_mode="preferred",
            shortfall_policy="topup_fixed",
            topup_limit=1,
        ),
    )
    assert result.draft["intent"] == "start"
    assert not result.hard_condition
    edited = _reduce(
        result.draft,
        UpdateLineOp(
            op="update_line",
            quantity=None,
            reuse_mode=None,
            topup_limit=None,
            recipients=["Both"],
            recipients_mode="append",
        ),
    )
    line = edited.draft["lines"][0]
    assert (line["quantity"], line["assignee_ids"]) == (3, ["emp", "ops"])
    assert (line["reuse_mode"], line["shortfall_policy"], line["topup_limit"]) == (
        "preferred",
        "topup_fixed",
        1,
    )
    for change in (
        UpdateLineOp(op="update_line", reuse_mode="required"),
        UpdateLineOp(op="update_line", shortfall_policy="block"),
    ):
        hard = _reduce(edited.draft, change)
        assert hard.hard_condition and hard.draft["lines"][0]["hard_condition"]
    cleared = _reduce(edited.draft, UpdateLineOp(op="update_line", recipients=[]))
    assert cleared.draft["lines"][0]["assignee_ids"] == []


def test_h09_only_business_turns_strip_chitchat():
    chitchat = ConversationalOp(op="chitchat")
    inquiry = AskInquiryOp(op="ask_inquiry", topic="directory_price", question="Price?")
    add = AddLineOp(op="add_line", item_id="ci-seat")
    plan = sanitize_and_order_ops(_proposal(chitchat, inquiry, add))
    assert plan.conversational_ops == []
    assert plan.inquiries == [inquiry] and plan.ordered_write_ops == [add]
    assert sanitize_and_order_ops(_proposal(chitchat)).conversational_ops == [chitchat]


def test_h11_collects_full_recipient_scope_before_any_inquiry():
    add = AddLineOp(op="add_line", item_id="ci-seat", recipients=["Kim", "Sam", "Kim"])
    update = UpdateLineOp(op="update_line", target_line_id="L1", recipients=["Sam", "Unknown"])
    policy = AskInquiryOp(op="ask_inquiry", topic="policy", question="What is allowed?")
    plan = sanitize_and_order_ops(_proposal(add, policy, update))
    assert plan.has_write_op and plan.requires_procurement_admit
    assert plan.recipients_to_check == ["Kim", "Sam", "Unknown"]
    assert plan.inquiries == plan.policy_inquiries == [policy]
    price = AskInquiryOp(op="ask_inquiry", topic="directory_price", question="Price?")
    denied = sanitize_and_order_ops(_proposal(price, add, policy), validation_denied=True)
    assert denied.ordered_write_ops == [] and denied.policy_inquiries == [policy]
    assert not sanitize_and_order_ops(_proposal(price)).requires_procurement_admit
    assert not sanitize_and_order_ops(_proposal(price)).policy_inquiries


def test_h12_metadata_before_lines_and_reversible_removal_update_add_order():
    draft = {"lines": [{"line_id": "L1", "item_id": "ci-seat", "quantity": 1}]}
    add = AddLineOp(op="add_line", item_id="design-seat", quantity=1)
    remove = RemoveLineOp(op="remove_line", target_line_id="L1")
    meta = SetDraftMetaOp(
        op="set_draft_meta", purpose="Test", budget_cents=0, deferred_assignment=False
    )
    plan = sanitize_and_order_ops(_proposal(add, remove, meta), draft=draft)
    assert plan.ordered_write_ops == [meta, remove, add]
    result = _reduce(draft, *plan.ordered_write_ops)
    assert result.draft["purpose"] == "Test"
    assert result.draft["budget_cents"] == 0
    assert result.draft["deferred_assignment"] is False
    assert result.draft["lines"][0]["line_id"] == "L2"
    update = UpdateLineOp(op="update_line", target_line_id="L2", quantity=2)
    plan = sanitize_and_order_ops(_proposal(add, update, remove), draft=result.draft)
    assert plan.ordered_write_ops == [remove, update, add]


@pytest.mark.parametrize(
    ("first", "second", "reason"),
    [
        (
            WithdrawProcurementOp(
                op="withdraw_procurement",
            ),
            AddLineOp(
                op="add_line",
            ),
            "withdrawal_with_draft_edit",
        ),
        (
            UpdateLineOp(op="update_line", target_item_id="ci-seat"),
            RemoveLineOp(op="remove_line", target_line_id="L1"),
            "update_and_remove_same_line",
        ),
        (
            UpdateLineOp(
                op="update_line",
            ),
            RemoveLineOp(op="remove_line", target_line_id="L1"),
            "update_and_remove_same_line",
        ),
    ],
)
def test_conflicts_block_all_writes(first, second, reason):
    plan = sanitize_and_order_ops(
        _proposal(first, second), draft={"lines": [{"line_id": "L1", "item_id": "ci-seat"}]}
    )
    assert plan.conflict_clarify and plan.conflict_reason == reason
    assert plan.ordered_write_ops == [] and plan.suppress_irreversible


@pytest.mark.parametrize(
    "action",
    [
        RequestQuoteOp(
            op="request_quote",
        ),
        WithdrawProcurementOp(op="withdraw_procurement", scope="topup"),
    ],
)
def test_irreversible_ops_are_last_and_fail_closed_after_validation(action):
    edit = SetDraftMetaOp(op="set_draft_meta", purpose="Test")
    policy = AskInquiryOp(op="ask_inquiry", topic="policy", question="What is allowed?")
    plan = sanitize_and_order_ops(_proposal(action, edit))
    assert plan.ordered_write_ops == [edit, action]
    assert plan.requested_quote is isinstance(action, RequestQuoteOp)
    assert plan.requested_withdraw is isinstance(action, WithdrawProcurementOp)
    mixed = sanitize_and_order_ops(_proposal(action, edit, policy))
    missing = sanitize_and_order_ops(_proposal(action, edit), missing_slots=True)
    denied = sanitize_and_order_ops(_proposal(action, edit), validation_denied=True)
    for suppressed, remaining in ((mixed, [edit]), (missing, [edit]), (denied, [])):
        assert suppressed.suppress_irreversible
        assert suppressed.suppressed_irreversible_ops == [action]
        assert suppressed.ordered_write_ops == remaining


def test_purchase_withdrawal_conflicts_with_quote_in_either_order():
    withdrawal = WithdrawProcurementOp(op="withdraw_procurement")
    quote = RequestQuoteOp(op="request_quote")
    for ops in ((withdrawal, quote), (quote, withdrawal)):
        plan = sanitize_and_order_ops(_proposal(*ops))
        assert plan.conflict_clarify and plan.conflict_reason == "withdrawal_with_quote"
        assert plan.ordered_write_ops == [] and plan.suppress_irreversible
        assert plan.requested_quote and plan.requested_withdraw
        assert plan.suppressed_irreversible_ops == list(ops)


@pytest.mark.parametrize(
    ("blocker", "action"),
    [
        (ConversationalOp(op="clarify_needed"), RequestQuoteOp(op="request_quote")),
        (ConversationalOp(op="out_of_scope"), RequestQuoteOp(op="request_quote")),
        (
            RouteOtherBusinessOp(op="route_other_business", business="onboarding"),
            WithdrawProcurementOp(op="withdraw_procurement"),
        ),
    ],
)
def test_unresolved_conversation_or_routing_suppresses_irreversible_actions(blocker, action):
    plan = sanitize_and_order_ops(_proposal(blocker, action))
    assert not plan.conflict_clarify and plan.suppress_irreversible
    assert plan.ordered_write_ops == []
    assert plan.suppressed_irreversible_ops == [action]
    assert [*plan.conversational_ops, *plan.routing_ops] == [blocker]


def test_stripped_chitchat_does_not_suppress_quote():
    quote = RequestQuoteOp(op="request_quote")
    plan = sanitize_and_order_ops(_proposal(ConversationalOp(op="chitchat"), quote))
    assert not plan.conversational_ops and not plan.suppress_irreversible
    assert plan.ordered_write_ops == [quote]


def test_null_lines_are_treated_as_absent_in_planner_and_reducer():
    draft = {"lines": None, "draft": {"lines": None}}
    add = AddLineOp(op="add_line", item_id="ci-seat", quantity=1)
    plan = sanitize_and_order_ops(_proposal(add), draft=draft)
    result = _reduce(draft, *plan.ordered_write_ops)
    assert result.draft["lines"][0]["line_id"] == "L1"
    assert draft["lines"] is None


def test_line_ambiguity_blocks_implicit_edits_even_before_appending():
    draft = {"lines": [{"line_id": "L1", "item_id": "ci-seat", "quantity": 2}]}
    updated = _reduce(
        draft,
        UpdateLineOp(op="update_line", quantity=7),
        AddLineOp(op="add_line", item_id="design-seat", quantity=1),
    )
    assert updated.ask_type == "line"
    assert [line["quantity"] for line in updated.draft["lines"]] == [2, 1]


def test_invalid_sku_and_unknown_people_do_not_enter_draft():
    draft = _reduce(
        None, AddLineOp(op="add_line", item_id="ci-seat", quantity=2, recipients=["Kim"])
    ).draft
    invalid = _reduce(
        draft,
        UpdateLineOp(op="update_line", new_item_id="invalid-seat", recipients=["Sam", "Unknown"]),
    )
    assert invalid.ask_type == "item" and invalid.invalid_item_id == "invalid-seat"
    assert invalid.draft["lines"][0]["item_id"] == "ci-seat"
    assert invalid.draft["lines"][0]["assignee_ids"] == ["emp"]
    pending = _reduce(draft, AddLineOp(op="add_line", item_id="invalid-seat", quantity=1))
    assert pending.pending_item_line_id == "L2" and pending.draft["lines"][1]["item_id"] is None


def test_legacy_saved_draft_gets_ids_without_rewriting_saved_form():
    saved = {"lines": [{"item_id": "ci-seat", "quantity": 3}]}
    legacy = {"draft": saved, "next_line_seq": 8}
    result = reduce_procurement_draft(
        legacy, [UpdateLineOp(op="update_line", quantity=2)], catalog={"ci-seat": {}}
    )
    assert result.draft["lines"][0]["line_id"] == "L8"
    assert result.draft["lines"][0]["quantity"] == 2
    assert result.draft["draft"] == saved == {"lines": [{"item_id": "ci-seat", "quantity": 3}]}


def test_withdrawn_draft_does_not_accept_edits():
    draft = {"intent": "withdrawn", "lines": [{"item_id": "ci-seat", "quantity": 2}]}
    result = _reduce(
        draft,
        AddLineOp(op="add_line", item_id="design-seat"),
        SetDraftMetaOp(op="set_draft_meta", budget_cents=0),
    )
    assert result.draft == draft and result.ask_type == "withdrawn"
    assert result.draft is not draft


class ProcurementDraftMachine(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.draft = {"lines": []}
        self.expected = {}
        self.high_water_mark = 0
        self.budget = None

    def apply(self, *ops):
        previous = self.draft
        snapshot = deepcopy(previous)
        plan = sanitize_and_order_ops(_proposal(*ops), draft=previous)
        result = _reduce(previous, *plan.ordered_write_ops)
        assert previous == snapshot
        self.draft = result.draft
        return result

    @rule(
        item=st.sampled_from([None, "ci-seat", "design-seat", "unknown-seat"]),
        quantity=st.integers(1, 30),
    )
    def add(self, item, quantity):
        result = self.apply(AddLineOp(op="add_line", item_id=item, quantity=quantity))
        self.high_water_mark += 1
        known_sku = item if item in {"ci-seat", "design-seat"} else None
        self.expected[f"L{self.high_water_mark}"] = (
            known_sku,
            quantity if quantity <= 10 else None,
            [],
        )
        pending = next((key for key, (sku, _, _) in self.expected.items() if sku is None), None)
        assert result.pending_item_line_id == pending
        if pending:
            assert result.ask_type == "item"
        elif quantity > 10:
            assert result.ask_type == "quantity"

    @precondition(lambda self: bool(self.expected))
    @rule(data=st.data(), quantity=st.one_of(st.none(), st.integers(1, 30)), append=st.booleans())
    def update(self, data, quantity, append):
        key = data.draw(st.sampled_from(tuple(self.expected)))
        item, old_quantity, previous_ids = self.expected[key]
        person = data.draw(st.sampled_from([None, "Kim", "Sam"]))
        self.apply(
            UpdateLineOp(
                op="update_line",
                target_line_id=key,
                quantity=quantity,
                recipients=[person] if person else None,
                recipients_mode=("append" if append else "replace") if person else None,
            )
        )
        expected_qty = old_quantity if quantity is None else quantity if quantity <= 10 else None
        ids = previous_ids
        if person:
            ids = list(dict.fromkeys([*(previous_ids if append else []), *_ASSIGNEES[person]]))
        self.expected[key] = (item, expected_qty, ids)

    @precondition(lambda self: bool(self.expected))
    @rule(data=st.data())
    def remove(self, data):
        key = data.draw(st.sampled_from(tuple(self.expected)))
        self.apply(RemoveLineOp(op="remove_line", target_line_id=key))
        del self.expected[key]

    @rule(budget=st.integers(0, 100_000_000))
    def set_budget(self, budget):
        self.apply(SetDraftMetaOp(op="set_draft_meta", budget_cents=budget))
        self.budget = budget

    @invariant()
    def exact_draft_projection(self):
        actual = [
            (line["line_id"], (line["item_id"], line["quantity"], line["assignee_ids"]))
            for line in self.draft["lines"]
        ]
        assert actual == list(self.expected.items())
        assert self.draft.get("next_line_seq", 1) == self.high_water_mark + 1
        assert self.draft.get("budget_cents") == self.budget
        assert bool(self.draft.get("quantity_pending")) == any(
            qty is None for _, qty, _ in self.expected.values()
        )


def test_procurement_draft_state_machine():
    # The constants cache is independent of the example database.
    set_hypothesis_home_dir(devnull)
    try:
        run_state_machine_as_test(
            ProcurementDraftMachine,
            settings=settings(
                max_examples=80, stateful_step_count=30, deadline=None, database=None
            ),
        )
    finally:
        set_hypothesis_home_dir(None)
