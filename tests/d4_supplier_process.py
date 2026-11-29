"""Real isolated supplier with explicit test clock/price controls."""

import os
from pathlib import Path
from types import SimpleNamespace

import uvicorn
from apps.mockcorp import procurement


def main():
    assert "/caseflow_verify_" in os.environ["DATABASE_URL"]
    original_time = procurement.time.time
    clock = Path(os.environ["CASEFLOW_P7_SUPPLIER_CLOCK_OFFSET"])
    procurement.time = SimpleNamespace(
        time=lambda: original_time() + (float(clock.read_text()) if clock.exists() else 0)
    )
    if os.environ.get("CASEFLOW_D4_CI_PRICE"):
        procurement.CATALOG["ci-seat"] = {
            **procurement.CATALOG["ci-seat"],
            "unit_price_cents": int(os.environ["CASEFLOW_D4_CI_PRICE"]),
        }
    uvicorn.run(
        "apps.mockcorp.main:app",
        host="127.0.0.1",
        port=int(os.environ["CASEFLOW_D4_SUPPLIER_PORT"]),
        log_level="info",
    )


if __name__ == "__main__":
    main()
