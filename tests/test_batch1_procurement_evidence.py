from tests.batch1_procurement_browser import classify_business_writes


def test_formal_quote_is_verification_not_business_execution_write():
    evidence = classify_business_writes(
        {
            "orders": 0,
            "seats": 0,
            "balance_cents": 0,
            "journal_total_cents": 0,
            "receipts": 0,
            "formal_quotes": 1,
        },
        application_writes=1,
    )

    assert evidence["application_requests"] == 1
    assert evidence["verification"] == {"supplier_formal_quotes": 1}
    assert evidence["execution"] == {
        "orders": 0,
        "seats": 0,
        "balance_cents": 0,
        "journal_total_cents": 0,
        "receipts": 0,
    }
    assert evidence["zero_business_writes"] is True


def test_order_write_is_not_zero_business_writes():
    evidence = classify_business_writes(
        {
            "orders": 1,
            "seats": 0,
            "balance_cents": 0,
            "journal_total_cents": 0,
            "receipts": 0,
            "formal_quotes": 1,
        },
        application_writes=0,
    )

    assert evidence["zero_business_writes"] is False
