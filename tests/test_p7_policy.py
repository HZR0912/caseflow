"""New effective procurement policy and reproducible source-backed explanations."""

from datetime import date

import pytest
from core.graph.workflow import PolicyEvidence
from core.rag.citations import verify_citation


@pytest.mark.parametrize(
    "query,clause,expected",
    [
        ("采购金额分级 两级异人审批", "002", "主管首关无订单、扣款"),
        ("阈值版本与在途规则", "013", "收紧使低额变高额"),
        ("入职整单关系", "014", "不再次付款"),
        ("退款条件", "009", "未确认退款不得回账"),
    ],
)
def test_current_procurement_evidence_and_historical_citations(query, clause, expected):
    evidence = PolicyEvidence()
    result = evidence.retrieve(query, date(2026, 11, 1))
    selected = [e for e in result if e["chunk_id"] == f"procurement-seat@2026.3#{clause}"]
    assert len(selected) == 1, [e["chunk_id"] for e in result]
    hit = selected[0]
    assert expected in hit["quote"]
    chunk = evidence.index.chunks[hit["chunk_id"]]
    assert verify_citation(chunk, hit["quote"]).ok
    doc = evidence.docs["procurement-seat@2026.3"]
    assert doc.body[hit["char_start"] : hit["char_end"]] == hit["quote"]
    for version in ("2026.1", "2026.2"):
        old = evidence.index.chunks[f"procurement-seat@{version}#002"]
        assert verify_citation(old, old.text).ok
    historical = evidence.retrieve("采购金额分级", date(2026, 10, 31))
    assert any(e["chunk_id"] == "procurement-seat@2026.2#002" for e in historical)
    assert not any(e["chunk_id"].startswith("procurement-seat@2026.3") for e in historical)
