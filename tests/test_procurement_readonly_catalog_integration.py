"""Read-only catalog browsing and estimates through the authorized HTTP API."""

import pytest

from tests.test_p0_p1_http_closure import auth
from tests.test_procurement_inquiries_integration import closed, inquire, inquiries, opa_server

__all__ = ["closed", "inquiries", "opa_server"]
pytestmark = pytest.mark.integration


async def test_ci_seat_alias_and_total_from_the_employee_handbook_stay_read_only(inquiries):
    c, calls = inquiries
    before = c["store"].snapshot(c["tenant"])
    paths = ("/v1/assistant/conversations", "/v1/approval-requests")
    headers = auth("emp")
    baseline = [await c["client"].get(path, headers=headers) for path in paths]
    assert all(response.status_code == 200 for response in baseline)

    first = await inquire(c, "directory_price", "CI 席位多少钱？先别提交。")
    assert first.status_code == 200
    assert first.json() == {
        "topic": "directory_price",
        "status": "found",
        "next_action": "none",
        "item": {"item_id": "ci-seat", "name": "持续集成席位"},
        "quantity": 1,
        "unit_price_cents": 5500,
        "estimate_cents": 5500,
        "currency": "CNY",
    }
    total = await inquire(
        c, "directory_price", "两席合计呢？", item_id=first.json()["item"]["item_id"]
    )
    assert total.status_code == 200
    assert total.json() == {**first.json(), "quantity": 2, "estimate_cents": 11000}
    unrelated = await inquire(c, "directory_price", "SCI 席位多少钱？")
    assert unrelated.json()["status"] == "empty"

    assert calls == [("GET", "/v1/money/catalog")] * 3
    assert c["store"].snapshot(c["tenant"]) == before
    final = [await c["client"].get(path, headers=headers) for path in paths]
    assert [response.json() for response in final] == [response.json() for response in baseline]


async def test_browse_and_compare_only_read_the_supplier_catalog(inquiries):
    c, calls = inquiries
    before = c["store"].snapshot(c["tenant"])
    browse = await inquire(c, "directory_price", "有哪些软件可以采购？", item_id="ci-seat")
    assert browse.status_code == 200, browse.text
    assert {entry["item"]["item_id"] for entry in browse.json()["items"]} == {
        "ci-seat",
        "code-seat",
        "design-seat",
        "observability-seat",
        "sandbox-seat",
    }
    comparison = await inquire(c, "directory_price", "code-seat 和 ci-seat 哪个便宜？")
    body = comparison.json()
    assert body["status"] == "found" and "item" not in body
    assert [(entry["item"]["item_id"], entry["unit_price_cents"]) for entry in body["items"]] == [
        ("code-seat", 120000),
        ("ci-seat", 5500),
    ]
    assert calls == [("GET", "/v1/money/catalog")] * 2
    assert c["store"].snapshot(c["tenant"]) == before


@pytest.mark.parametrize(
    ("text", "item_id", "quantity", "estimate"),
    [
        ("两席呢", "ci-seat", 2, 11000),
        ("1,000 席呢？", "ci-seat", 1000, 5500000),
        ("１，０００席呢", "ci-seat", 1000, 5500000),
        ("代码托管席位多少钱？", "code-seat", 1, 120000),
    ],
)
async def test_single_price_keeps_legacy_structure(inquiries, text, item_id, quantity, estimate):
    c, _ = inquiries
    response = await inquire(c, "directory_price", text, item_id="ci-seat")
    assert response.status_code == 200, response.text
    assert response.json() == {
        "topic": "directory_price",
        "status": "found",
        "next_action": "none",
        "item": {
            "item_id": item_id,
            "name": "持续集成席位" if item_id == "ci-seat" else "代码托管席位",
        },
        "quantity": quantity,
        "unit_price_cents": 5500 if item_id == "ci-seat" else 120000,
        "estimate_cents": estimate,
        "currency": "CNY",
    }


@pytest.mark.parametrize("text", ["ci-seat 1,001 席多少钱", "ci-seat 1,00 席多少钱"])
async def test_out_of_range_or_bad_grouping_is_not_a_smaller_quantity(inquiries, text):
    c, _ = inquiries
    response = await inquire(c, "directory_price", text)
    assert response.json()["status"] == "incomplete"


async def test_unauthorized_browse_never_reads_supplier(inquiries):
    c, calls = inquiries
    response = await inquire(c, "directory_price", "软件采购目录", "intern")
    assert response.json() == {
        "topic": "directory_price",
        "status": "denied",
        "next_action": "none",
    }
    assert calls == []
