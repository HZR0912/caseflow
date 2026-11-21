"""Verifiable policy explanations; never a source of execution authority."""

from datetime import UTC, datetime

from core.graph.workflow import PolicyEvidence


def explain(*, refund=False):
    index = PolicyEvidence()
    clauses = {}
    queries = ["采购金额分级 两级异人审批", "阈值版本与在途规则"]
    queries.append("退款条件" if refund else "报价与确认 席位绑定")
    for query in queries:
        for item in index.retrieve(query, datetime.now(UTC).date()):
            if item["chunk_id"].startswith("procurement-seat@"):
                clauses[item["chunk_id"]] = item
    return list(clauses.values())
