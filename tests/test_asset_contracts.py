"""Shared HTTP/future MCP schema rejects ambiguous factual declarations."""

import pytest
from core.assets.contracts import LicenseFacts, RepoFacts
from pydantic import ValidationError


def test_duplicate_owner_does_not_become_coownership():
    with pytest.raises(ValidationError, match="duplicate_owner_account"):
        RepoFacts(owner_account_ids=["one", "one"], ownership_complete=True)


def test_future_fees_cannot_be_claimed_complete_without_charge_facts():
    with pytest.raises(ValidationError, match="complete_costs_require"):
        LicenseFacts(
            currency="CNY",
            cost_department_id="front",
            costs_complete=True,
            subscription_status="active",
            renewal="enabled",
            next_charge_cents=1,
        )
