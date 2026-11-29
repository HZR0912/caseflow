"""P5 uses effective policy sources without rewriting frozen historical citations.

These tests exercise the production PolicyEvidence retrieval and source slicing;
the SQL and real API/OPA paths remain separate integration checks.
"""

from copy import deepcopy
from datetime import date

import pytest
from core.graph.workflow import PolicyEvidence
from core.rag.citations import verify_citation


@pytest.mark.parametrize(
    "query,clause,current_text,historical_text",
    [
        ("入职开通", "002", "不需再次点击开工", "按冻结计划显式开工"),
        ("权限分级", "005", "独立安全关口", "多关口尚未开放时"),
    ],
)
def test_p5_policy_effective_version_and_historical_source_slices(
    query, clause, current_text, historical_text
):
    evidence = PolicyEvidence()
    by_id = evidence.index.chunks
    previous = by_id[f"access-control@2026.2#{clause}"]
    frozen = {
        "chunk_id": previous.chunk_id,
        "source": previous.source,
        "quote": previous.text,
        "char_start": previous.char_start,
        "char_end": previous.char_end,
    }
    original = deepcopy(frozen)
    for as_of, version, text in (
        (date(2026, 10, 28), "2026.2", historical_text),
        (date(2026, 10, 30), "2026.3", current_text),
    ):
        result = evidence.retrieve(query, as_of)
        selected = [e for e in result if e["chunk_id"] == f"access-control@{version}#{clause}"]
        assert len(selected) == 1
        hit = selected[0]
        assert text in hit["quote"]
        assert hit["source"] == f"access-control@{version}.md"
        doc = evidence.docs[f"access-control@{version}"]
        assert doc.body[hit["char_start"] : hit["char_end"]] == hit["quote"]
        assert verify_citation(by_id[hit["chunk_id"]], hit["quote"]).ok
        assert not any(
            e["chunk_id"].startswith("access-control@")
            and e["chunk_id"].endswith("#" + clause)
            and e["chunk_id"] != hit["chunk_id"]
            for e in result
        )
        ranked = evidence.index.search(query, top_k=10, as_of=as_of)
        if version == "2026.2":
            assert not any(
                h.chunk_id.startswith("access-control@2026.3#")
                for h in [*ranked.hits, *ranked.superseded]
            )
        else:
            assert previous.chunk_id in {h.chunk_id for h in ranked.superseded}

    # The new corpus leaves the old source, offsets and quote usable as-is.
    assert frozen == original
    old_doc = evidence.docs["access-control@2026.2"]
    assert old_doc.body[frozen["char_start"] : frozen["char_end"]] == frozen["quote"]
    assert verify_citation(previous, frozen["quote"]).ok
    assert not verify_citation(by_id[f"access-control@2026.3#{clause}"], frozen["quote"]).ok
