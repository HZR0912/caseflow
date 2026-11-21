"""P7 supplier-facing reads: catalog, signed quote, balance and journal.

CaseFlow never computes a price. It asks MockCorp with the server-side service
credential and stores the signed quote token in the frozen plan.
"""

from __future__ import annotations

import httpx
from core.errors import ApprovalError
from core.graph.contracts import QuoteVersionBinding, StrictModel
from pydantic import Field


class BillingTerms(StrictModel):
    # Optional for frozen legacy quotes: absence is an unknown financial fact.
    term_days: int | None = Field(default=None, strict=True, gt=0)
    billing_model: str | None = None
    renewal: str | None = None
    next_charge_cents: int | None = Field(default=None, strict=True, ge=0)


class CatalogItem(BillingTerms):
    item_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=100)
    vendor: str = Field(min_length=1, max_length=100)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    unit_price_cents: int = Field(strict=True, ge=0)
    seats: int = Field(strict=True, ge=0)


class Quote(BillingTerms):
    quote_id: str | None = None
    subtotal_cents: int | None = None
    fees_cents: int = Field(default=0, strict=True, ge=0)
    tax_cents: int = Field(default=0, strict=True, ge=0)
    discount_cents: int = Field(default=0, strict=True, ge=0)
    quote: str = Field(min_length=1, max_length=8192)
    item_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=100)
    vendor: str = Field(min_length=1, max_length=100)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    quantity: int = Field(strict=True, gt=0)
    unit_price_cents: int = Field(strict=True, ge=0)
    total_cents: int = Field(strict=True, ge=0)
    catalog_version: str = Field(min_length=1, max_length=64)
    available_seats: int = Field(strict=True, ge=0)
    valid_until: str = Field(min_length=1)
    # Supplier envelope fields are retained so the buyer can bind the opaque
    # quote to its tenant and expiry when it is frozen into an approval plan.
    purpose: str = Field(min_length=1, max_length=64)
    tenant: str = Field(min_length=1, max_length=200)
    expires_at: int = Field(strict=True, ge=0)

    def binding(self) -> QuoteVersionBinding:
        return QuoteVersionBinding(
            provider_id="mockcorp",
            quote_id=self.quote,
            version=self.catalog_version,
            digest=_digest(self.model_dump(mode="json", exclude_unset=True)),
            currency=self.currency,
            quantity=self.quantity,
            unit_price_cents=self.unit_price_cents,
            total_cents=self.total_cents,
            valid_until=self.valid_until,
        )


def _digest(value) -> str:
    from core.graph.approval_service import digest

    return digest(value)


class AccountView(StrictModel):
    balance_cents: int = Field(strict=True, ge=0)
    available_balance_cents: int = Field(strict=True, ge=0)
    journal_total_cents: int = Field(strict=True)
    entry_count: int = Field(strict=True, ge=0)
    reconciled: bool


class LedgerPage(StrictModel):
    items: list[dict]
    next_after_id: int | None = None
    journal_total_cents: int = Field(strict=True)
    entry_count: int = Field(strict=True, ge=0)
    state_balance_cents: int | None = None


async def catalog(client: httpx.AsyncClient, base_url: str, bearer: str) -> list[CatalogItem]:
    response = await client.get(
        base_url + "/v1/money/catalog", headers={"Authorization": bearer}, timeout=10
    )
    _raise_for(response, "procurement_catalog_unavailable")
    body = response.json()
    return [CatalogItem.model_validate(item) for item in body.get("items", [])]


async def quote(
    client: httpx.AsyncClient, base_url: str, bearer: str, item_id: str, quantity: int
) -> Quote:
    response = await client.post(
        base_url + "/v1/money/quotes",
        json={"item_id": item_id, "quantity": quantity},
        headers={"Authorization": bearer},
        timeout=10,
    )
    if response.status_code == 404:
        raise ApprovalError(404, "procurement_item_unknown")
    if response.status_code == 409:
        raise ApprovalError(409, "procurement_supplier_qualification_changed")
    _raise_for(response, "procurement_quote_unavailable")
    return Quote.model_validate(response.json())


async def ledger(
    client: httpx.AsyncClient, base_url: str, bearer: str, after_id: int = 0, limit: int = 100
) -> LedgerPage:
    response = await client.get(
        base_url + "/v1/money/ledger",
        params={"after_id": after_id, "limit": limit},
        headers={"Authorization": bearer},
        timeout=10,
    )
    _raise_for(response, "procurement_ledger_unavailable")
    return LedgerPage.model_validate(response.json())


async def confirm_quote(client, base_url, bearer, token):
    response = await client.post(
        base_url + "/v1/money/quotes/confirm",
        json={"quote": token},
        headers={"Authorization": bearer},
        timeout=10,
    )
    if response.status_code == 409:
        raise ApprovalError(409, "procurement_quote_changed_or_expired")
    _raise_for(response, "procurement_quote_unavailable")
    return Quote.model_validate(response.json())


def _raise_for(response: httpx.Response, detail: str) -> None:
    if response.status_code >= 400:
        raise ApprovalError(503, detail)
