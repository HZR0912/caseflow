"""评测制度检索；默认离线纯 BM25。指定隔离 PostgreSQL DSN 时并排评测线上路径。"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from collections.abc import Iterable
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.rag.chunking import Chunk, PolicyDoc, load_corpus  # noqa: E402
from core.rag.embedder import HashingEmbedder, make_online_embedder  # noqa: E402
from core.rag.ingest import CONTEXT_PREFIX_SOURCE, with_context_prefixes  # noqa: E402
from core.rag.offline import OfflineIndex  # noqa: E402
from core.rag.query_context import PreparedQuery, prepare_eval_query  # noqa: E402
from core.rag.ranking import Candidate, Ranked, section_key_of, version_key  # noqa: E402
from core.rag.store import PolicyStore  # noqa: E402

CASES = ROOT / "eval" / "rag_cases.json"
POLICIES = ROOT / "data" / "policies"


def load_cases(path: Path | None = None) -> tuple[str, list[dict]]:
    payload = json.loads((path or CASES).read_text(encoding="utf-8"))
    date.fromisoformat(payload["as_of"])
    return payload["as_of"], payload["cases"]


def clause_key(item: Candidate | Chunk) -> tuple[str, str]:
    return item.doc_key, section_key_of(item.section_path)


def version_order(item: PolicyDoc | Chunk) -> tuple[date, tuple[int, ...]]:
    return item.effective_date, version_key(item.version)


def prepare_inputs(
    cases: list[dict], default_as_of: str, chunks: list[Chunk]
) -> list[tuple[dict, PreparedQuery]]:
    by_id = {chunk.chunk_id: chunk for chunk in chunks}
    seen = set()
    inputs = []
    for case in cases:
        case_id = case["id"]
        if case_id in seen:
            raise ValueError(f"重复用例 ID: {case_id}")
        seen.add(case_id)
        prepared = prepare_eval_query(case, default_as_of)
        expected_ids = case["expect"]
        old_ids = case.get("superseded_expect", [])
        if not expected_ids or set(expected_ids) & set(old_ids):
            raise ValueError(f"{case_id}: expect 为空或与 superseded_expect 重叠")
        for chunk_id in [*expected_ids, *old_ids]:
            chunk = by_id.get(chunk_id)
            if (
                chunk is None
                or chunk.effective_date > prepared.as_of
                or (prepared.doc_keys is not None and chunk.doc_key not in prepared.doc_keys)
            ):
                raise ValueError(f"{case_id}: {chunk_id} 不存在或不符合日期/文档范围")
        expected = [by_id[chunk_id] for chunk_id in expected_ids]
        if any(c.superseded_date and c.superseded_date < prepared.as_of for c in expected):
            raise ValueError(f"{case_id}: expect 含已废止条款")
        for chunk_id in old_ids:
            old = by_id[chunk_id]
            if not any(
                clause_key(old) == clause_key(new) and version_order(old) < version_order(new)
                for new in expected
            ):
                raise ValueError(f"{case_id}: {chunk_id} 未对齐到 expect 中的较新条款")
        inputs.append((case, prepared))
    return inputs


def search_args(prepared: PreparedQuery, top_k: int) -> dict:
    return {
        "top_k": max(3, top_k),
        "as_of": prepared.as_of,
        "doc_keys": prepared.doc_keys,
        "extra_queries": prepared.extra_queries,
        "include_superseded": True,
    }


def valid_offset(hit: Candidate, doc: PolicyDoc | None) -> bool:
    return (
        doc is not None
        and hit.source == doc.source
        and 0 <= hit.char_start < hit.char_end <= len(doc.body)
        and doc.body[hit.char_start : hit.char_end] == hit.text
    )


def score_case(
    case: dict,
    prepared: PreparedQuery,
    ranked: Ranked,
    docs: dict[tuple[str, str], PolicyDoc],
    top_k: int,
) -> dict:
    def source(hit: Candidate) -> PolicyDoc | None:
        return docs.get((hit.doc_key, hit.version))

    found = [hit.chunk_id for hit in ranked.hits]
    superseded = [hit.chunk_id for hit in ranked.superseded]
    returned = [*ranked.hits, *ranked.superseded]
    offset_failures = [hit.chunk_id for hit in returned if not valid_offset(hit, source(hit))]
    expected = set(case["expect"])
    expected_old = set(case.get("superseded_expect", []))
    rank = next((i for i, chunk_id in enumerate(found, 1) if chunk_id in expected), None)
    hit_at_k = rank is not None and rank <= top_k

    version_errors = []
    for hit in returned:
        doc = source(hit)
        if doc is None or doc.effective_date > prepared.as_of:
            version_errors.append(f"文档未知或尚未生效: {hit.chunk_id}")
        if prepared.doc_keys is not None and hit.doc_key not in prepared.doc_keys:
            version_errors.append(f"超出文档范围: {hit.chunk_id}")
    current = {}
    for hit in ranked.hits:
        doc = source(hit)
        key = clause_key(hit)
        if doc and doc.superseded_date and doc.superseded_date < prepared.as_of:
            version_errors.append(f"已废止条款出现在 hits: {hit.chunk_id}")
        if key in current:
            version_errors.append(f"同一条款重复出现在 hits: {hit.chunk_id}")
        current[key] = doc
    for hit in ranked.superseded:
        old, new = source(hit), current.get(clause_key(hit))
        if old is None or new is None or version_order(old) >= version_order(new):
            version_errors.append(f"历史版本未对齐到较新条款: {hit.chunk_id}")
    if expected_old:
        if not hit_at_k:
            version_errors.append(f"现行预期条款未进入 top-{top_k}")
        if expected_old.intersection(found):
            version_errors.append("预期历史条款出现在 hits")
        matching_clauses = {clause_key(h) for h in ranked.hits[:top_k] if h.chunk_id in expected}
        aligned = {h.chunk_id for h in ranked.superseded if clause_key(h) in matching_clauses}
        if missing := expected_old - aligned:
            version_errors.append(f"缺少对齐的预期历史条款: {sorted(missing)}")

    return {
        "id": case["id"],
        "query": prepared.query,
        "as_of": prepared.as_of.isoformat(),
        "doc_keys": prepared.doc_keys,
        "extra_queries": prepared.extra_queries,
        "multi_turn": bool(case.get("history")),
        "hit": hit_at_k,
        "rank": rank,
        "top1": found[0] if found else None,
        "hits": found,
        "superseded": superseded,
        "expected": case["expect"],
        "expected_superseded": sorted(expected_old),
        "superseded_ok": not version_errors if expected_old or version_errors else None,
        "version_errors": version_errors,
        "offset_verified": len(returned) - len(offset_failures),
        "offset_returned": len(returned),
        "offset_failures": offset_failures,
        "routes": ranked.routes,
        "degraded_routes": ranked.degraded_routes,
    }


def summarise(rows: list[dict]) -> dict:
    n = len(rows)
    version_checks = [row["superseded_ok"] for row in rows if row["superseded_ok"] is not None]
    offsets = sum(row["offset_returned"] for row in rows)
    verified = sum(row["offset_verified"] for row in rows)
    return {
        "n": n,
        "recall": sum(row["hit"] for row in rows) / n if n else None,
        "mrr": sum(1 / row["rank"] for row in rows if row["hit"]) / n if n else None,
        "top1": sum(row["rank"] == 1 for row in rows) / n if n else None,
        "top3": sum(row["rank"] in (1, 2, 3) for row in rows) / n if n else None,
        "version_conflict": sum(version_checks) / len(version_checks) if version_checks else None,
        "version_checked": len(version_checks),
        "offset_verified": verified,
        "offset_returned": offsets,
        "offset_accuracy": verified / offsets if offsets else None,
    }


def make_report(rows: list[dict], mode: str, embedder: str | None, top_k: int, chunks: int) -> dict:
    return {
        **summarise(rows),
        "mode": mode,
        "embedder": embedder,
        "top_k": top_k,
        "retrieved_top_k": max(3, top_k),
        "chunks": chunks,
        "single_turn": summarise([row for row in rows if not row["multi_turn"]]),
        "multi_turn": summarise([row for row in rows if row["multi_turn"]]),
        "rewritten_queries": sum(bool(row["extra_queries"]) for row in rows),
        "nonempty_routes": dict(Counter(route for row in rows for route in row["routes"])),
        "failed_routes": dict(Counter(route for row in rows for route in row["degraded_routes"])),
        "rows": rows,
    }


def evaluate_offline(
    inputs: list[tuple[dict, PreparedQuery]],
    chunks: list[Chunk],
    docs: dict[tuple[str, str], PolicyDoc],
    top_k: int,
    *,
    with_vector: bool = False,
) -> dict:
    embedder = HashingEmbedder() if with_vector else None
    index = OfflineIndex(chunks, embedder)
    rows = [
        score_case(
            case,
            prepared,
            index.search(prepared.query, **search_args(prepared, top_k), with_vector=with_vector),
            docs,
            top_k,
        )
        for case, prepared in inputs
    ]
    mode = "offline-hybrid(noise)" if with_vector else "offline-text"
    return make_report(rows, mode, embedder.name if embedder else None, top_k, len(chunks))


async def evaluate_online(
    url: str,
    inputs: list[tuple[dict, PreparedQuery]],
    chunks: list[Chunk],
    docs: dict[tuple[str, str], PolicyDoc],
    top_k: int,
) -> dict:
    embedder = make_online_embedder()
    rows = []
    try:
        async with PolicyStore(url, embedder) as store:
            await store.ingest(chunks, embed=embedder is not None)
            for case, prepared in inputs:
                ranked = await store.search(prepared.query, **search_args(prepared, top_k))
                row = score_case(case, prepared, ranked, docs, top_k)
                expected = {"vector"}
                if prepared.extra_queries:
                    expected.add("vector_rewrite_1")
                if embedder is None:
                    state = "disabled-missing-api-key"
                elif expected.isdisjoint(ranked.routes):
                    state = (
                        "vector-failed"
                        if expected.intersection(ranked.degraded_routes)
                        else "no-vector-candidates"
                    )
                elif not expected.issubset(ranked.routes) or ranked.degraded_routes:
                    state = "partial"
                else:
                    state = "hybrid"
                row["online_vector_state"] = state
                rows.append(row)
    finally:
        if embedder is not None:
            embedder.close()

    states = Counter(row["online_vector_state"] for row in rows)
    if not (states["hybrid"] or states["partial"]):
        mode = "online-text-degraded"
    elif states["hybrid"] == len(rows):
        mode = "online-hybrid"
    else:
        mode = "online-hybrid-degraded"
    report = make_report(rows, mode, embedder.name if embedder else None, top_k, len(chunks))
    report["online_vector_states"] = dict(states)
    return report


def print_metrics(label: str, report: dict, top_k: int) -> None:
    def rate(key: str) -> str:
        return "n/a" if report[key] is None else f"{report[key]:.3f}"

    print(
        f"  {label} (n={report['n']}): Top-1 Recall {rate('top1')}  Top-3 Recall {rate('top3')}  "
        f"Recall@{top_k} {rate('recall')}  MRR@{top_k} {rate('mrr')}  "
        f"版本冲突 {rate('version_conflict')} (n={report['version_checked']})  "
        f"原文偏移 {report['offset_verified']}/{report['offset_returned']}"
    )


def print_report(report: dict) -> None:
    print(f"\n模式: {report['mode']}  语料块: {report['chunks']}  前缀: {report['prefix_source']}")
    for label, metrics in (
        ("汇总", report),
        ("单轮", report["single_turn"]),
        ("多轮", report["multi_turn"]),
    ):
        print_metrics(label, metrics, report["top_k"])
    if "online_vector_states" in report:
        print(f"  线上向量状态: {report['online_vector_states']}")
    print(f"  非空路: {report['nonempty_routes']}  失败路: {report['failed_routes']}")
    for row in report["rows"]:
        if not row["hit"]:
            print(f"  未命中 {row['id']}: 预期 {row['expected']}，Top-1 {row['top1']}")
        for error in row["version_errors"]:
            print(f"  版本失败 {row['id']}: {error}")
        if row["offset_failures"]:
            print(f"  偏移失败 {row['id']}: {row['offset_failures']}")


def passes_gates(reports: Iterable[dict]) -> bool:
    return all(
        report["recall"] is not None
        and report["recall"] >= 0.75
        and not any(row["version_errors"] for row in report["rows"])
        and 0 < report["offset_returned"] == report["offset_verified"]
        for report in reports
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", help="迁移后的隔离 PostgreSQL DSN；评测会入库并覆盖向量")
    parser.add_argument("--with-vector", action="store_true", help="另测离线哈希融合，仅验证管线")
    parser.add_argument("--no-context-prefixes", action="store_true", help="禁用语境前缀以便对照")
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--cases", type=Path, help="指定有日期的评测用例集")
    parser.add_argument("--json", type=Path, help="把结果写到该路径")
    args = parser.parse_args()
    if args.top_k < 1:
        parser.error("--top-k 必须为正整数")
    as_of, cases = load_cases(args.cases)
    chunks, documents = load_corpus(POLICIES)
    docs = {(doc.doc_key, doc.version): doc for doc in documents}
    inputs = prepare_inputs(cases, as_of, chunks)
    prefixes_enabled = not args.no_context_prefixes
    if prefixes_enabled:
        chunks = with_context_prefixes(chunks)

    reports = [evaluate_offline(inputs, chunks, docs, args.top_k)]
    if args.with_vector:
        reports.append(evaluate_offline(inputs, chunks, docs, args.top_k, with_vector=True))
    if args.database_url:
        reports.append(
            asyncio.run(
                evaluate_online(args.database_url, inputs, chunks, docs, args.top_k),
                loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else None,
            )
        )
    for report in reports:
        report["prefixes_enabled"] = prefixes_enabled
        report["prefix_source"] = CONTEXT_PREFIX_SOURCE if prefixes_enabled else "disabled"
        print_report(report)

    if args.json:
        result = reports[0] if len(reports) == 1 else {"reports": reports}
        args.json.write_text(
            json.dumps({"as_of": as_of, **result}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"\n已写入 {args.json}")
    return 0 if passes_gates(reports) else 1


if __name__ == "__main__":
    raise SystemExit(main())
