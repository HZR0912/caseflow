"""Readiness under the explicit unlimited-budget switch. No network, no database."""

import pytest
from apps.api.settings import PlanningProvider, Settings
from core.assistant.model import ConfiguredModel
from pydantic import SecretStr


def provider(**overrides):
    values = dict(
        name="explicit_double",
        model="synthetic-json",
        base_url="https://model.invalid/v1",
        api_key=SecretStr("synthetic-not-a-secret"),
        input_usd_per_million=1,
        output_usd_per_million=1,
    )
    return PlanningProvider(**{**values, **overrides})


def model(**overrides):
    values = dict(
        _env_file=None,
        assistant_model_enabled=True,
        assistant_budget_unlimited=True,
        assistant_budget_id="",
        assistant_budget_usd=0,
        planning_providers=[provider()],
    )
    return ConfiguredModel(Settings(**{**values, **overrides}))


def test_switch_is_off_by_default(monkeypatch):
    monkeypatch.delenv("ASSISTANT_BUDGET_UNLIMITED", raising=False)
    assert Settings(_env_file=None).assistant_budget_unlimited is False


def test_unlimited_switch_makes_an_enabled_priced_model_ready_without_a_budget():
    ready = model()
    assert ready.readiness() is None
    assert ready.uncapped() is True


def test_without_the_switch_a_missing_budget_still_blocks():
    blocked = model(assistant_budget_unlimited=False)
    assert blocked.readiness() == "model_budget_not_authorized"
    assert blocked.uncapped() is False


def test_configured_budget_takes_precedence_over_the_switch():
    # Approved evaluation batches pin an ID and amount; they must keep their ceiling.
    capped = model(assistant_budget_id="approved-batch", assistant_budget_usd=0.12)
    assert capped.readiness() is None
    assert capped.uncapped() is False


@pytest.mark.parametrize(
    "overrides,reason",
    [
        (dict(assistant_model_enabled=False), "model_not_enabled"),
        (dict(planning_providers=[]), "model_not_configured"),
        (
            dict(planning_providers=[provider(input_usd_per_million=None)]),
            "model_pricing_not_configured",
        ),
    ],
)
def test_switch_never_bypasses_enablement_configuration_or_pricing(overrides, reason):
    assert model(**overrides).readiness() == reason
