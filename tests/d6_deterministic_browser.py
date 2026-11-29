"""Unpaid full UI/approval harness check. ScriptedModel is explicitly labelled test_model."""

import json

import pytest
from scripts.d6_budget import JOURNAL

from tests import d6_model_browser as browser
from tests.test_asset_inventory_integration import assets, closed, opa_server

__all__ = ["assets", "closed", "opa_server"]
pytestmark = pytest.mark.integration


def unpaid(monkeypatch):
    monkeypatch.setenv("CASEFLOW_D6_SCRIPTED_MODEL", "yes")
    monkeypatch.setenv("CASEFLOW_D6_BATCH", "deterministic-browser-r1")


def assert_no_paid_attempt():
    assert not any(
        json.loads(p.read_text())["batch"] == "deterministic-browser-r1"
        for p in JOURNAL.with_suffix(".attempts").glob("*.json")
    )


@pytest.mark.parametrize("operation", ["offboarding", "role_change", "temporary_access"])
async def test_scripted_full_original_pages(closed, monkeypatch, operation):
    unpaid(monkeypatch)
    monkeypatch.setenv("CASEFLOW_D6_SMOKE_APPROVED", "yes")
    await browser.test_real_model_personnel_browser(closed, operation)
    assert_no_paid_attempt()


async def test_scripted_protected_page(assets, monkeypatch):
    unpaid(monkeypatch)
    await browser.test_real_model_protected_blocker_browser(assets)
    assert_no_paid_attempt()
