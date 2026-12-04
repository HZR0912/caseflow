"""W3 检索管线：切块、分词、融合、版本解析、引用校验。

这组测试**不需要 Postgres、不需要 API key**，因此能进 CI 的 lint job，
每次提交都跑。线上路径（`PolicyStore`）的正确性另由集成测试覆盖。
"""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

import pytest
from core.rag.bm25 import BM25
from core.rag.chunking import index_text, load_corpus, parse_document
from core.rag.citations import check_answer, verify_citation
from core.rag.embedder import HashingEmbedder, cosine
from core.rag.ingest import with_context_prefixes
from core.rag.offline import OfflineIndex
from core.rag.query_context import (
    needs_coreference_rewrite,
    prepare_eval_query,
    rewrite_policy_query,
)
from core.rag.ranking import (
    Candidate,
    align_superseded,
    resolve_versions,
    rrf_fuse,
    section_key_of,
)
from core.rag.tokenizer import normalize, to_or_tsquery, to_tsquery_text, tokenize

POLICIES = Path(__file__).resolve().parents[1] / "data" / "policies"
AS_OF = date(2026, 4, 1)
EARLY = date(2025, 6, 1)


@pytest.fixture(scope="module")
def corpus():
    return load_corpus(POLICIES)


# ---------------------------------------------------------------- chunking
def test_chunk_slices_reproduce_source_exactly(corpus):
    """char_start/char_end 必须能逐字还原——这是引用校验的地基。"""
    chunks, docs = corpus
    by_doc = {(doc.doc_key, doc.version): doc for doc in docs}
    for chunk in chunks:
        doc = by_doc[chunk.doc_key, chunk.version]
        assert doc.body[chunk.char_start : chunk.char_end] == chunk.text
        assert chunk.text.strip() == chunk.text


def test_chunks_are_clause_level_not_article_level(corpus):
    chunks, _ = corpus
    travel = [c for c in chunks if c.doc_key == "travel-expense"]
    # 两个版本 × 十余条；如果退回按章切，总数会掉到个位数
    assert len(travel) > 20
    assert all("条" in c.section_path.rsplit(" > ", 1)[-1] for c in travel)
    assert all(c.section_path.count("章") <= 1 for c in travel)


# 以下三条是外部审查发现的问题的回归测试。
# 共同点：**slice == text 的自洽性测试抓不到它们**——两边是同一段错误文本。
def test_chunk_never_contains_another_heading(corpus):
    """回归：块的终点曾是「下一个 ###」，于是每章末条把下一章的 `## X 章` 吞进正文。"""
    chunks, _ = corpus
    offenders = [c.chunk_id for c in chunks if re.search(r"^#{1,6}\s", c.text, re.M)]
    assert offenders == [], f"这些块里混入了标题：{offenders}"


def test_section_path_includes_chapter(corpus):
    """回归：标题栈只处理了 ###，section_path 里从来没有章这一层。"""
    chunks, _ = corpus
    assert all("章" in c.section_path for c in chunks), (
        f"缺少章路径的块：{[c.chunk_id for c in chunks if '章' not in c.section_path][:5]}"
    )
    sample = next(c for c in chunks if c.chunk_id == "travel-expense@2026.1#005")
    assert sample.section_path == "差旅费用管理办法 > 第三章 住宿标准 > 第 6 条 国内住宿标准"


def test_document_requires_front_matter(tmp_path):
    path = tmp_path / "bad.md"
    path.write_text("# 没有 front matter\n", encoding="utf-8")
    with pytest.raises(ValueError, match="front matter"):
        parse_document(path)


def test_document_requires_fields(tmp_path):
    path = tmp_path / "bad.md"
    path.write_text("---\ndoc_key: x\n---\n正文\n", encoding="utf-8")
    with pytest.raises(ValueError, match="缺少字段"):
        parse_document(path)


def test_version_is_per_chunk(corpus):
    chunks, _ = corpus
    versions = {c.version for c in chunks if c.doc_key == "travel-expense"}
    assert versions == {"2025.2", "2026.1"}


# --------------------------------------------------------------- tokenizer
def test_tokenizer_is_deterministic():
    text = "实习生的账号最长多久失效？90 天"
    assert tokenize(text) == tokenize(text)
    assert "90" in tokenize(text)


def test_tokenizer_keeps_latin_and_numbers_whole():
    tokens = tokenize("Grus japonensis 与 3000 元")
    assert "grus" in tokens and "japonensis" in tokens and "3000" in tokens


def test_tokenizer_folds_fullwidth_digits():
    assert tokenize("３０００") == tokenize("3000")


def test_normalize_collapses_whitespace():
    assert normalize("a  \n b") == "a b"


def test_document_tokens_preserve_term_frequency():
    assert to_tsquery_text(["a", "b", "a"]) == "a b a"
    assert to_or_tsquery(["a", "b", "a"]) == "a | b"


# ------------------------------------------------------------------- bm25
def test_bm25_ranks_exact_term_first(corpus):
    chunks, _ = corpus
    index = BM25([(c.chunk_id, f"{c.title} {c.section_path} {c.text}") for c in chunks])
    hits = index.search("实习生 账号 有效期", 5)
    assert hits[0][0].startswith("access-control")
    assert "003" in hits[0][0]


def test_bm25_returns_nothing_for_empty_query(corpus):
    chunks, _ = corpus
    index = BM25([(c.chunk_id, c.text) for c in chunks])
    assert index.search("") == []


# -------------------------------------------------------------------- rrf
def test_rrf_rewards_agreement():
    """两路都排第一的 a 得分最高；b、c 互换第 2/第 3，得分相同（RRF 只看名次）。"""
    fused = rrf_fuse([["a", "b", "c"], ["a", "c", "b"]])
    assert fused["a"] > fused["b"]
    assert fused["b"] == pytest.approx(fused["c"])
    # a 在两路都是 #1，因此等于两倍的单路 #1 得分
    assert fused["a"] == pytest.approx(2 / 61)


def test_rrf_ignores_score_scale():
    """RRF 只看排名：两个量纲完全不同的路照样能融合。"""
    assert rrf_fuse([["x"], ["x"]])["x"] == pytest.approx(2 / 61)


# --------------------------------------------------------- version resolve
def _candidate(chunk_id, doc_key, version, path, effective, score=1.0):
    return Candidate(
        chunk_id=chunk_id,
        doc_key=doc_key,
        version=version,
        title=doc_key,
        section_path=path,
        section_key=section_key_of(path),
        text="",
        source="",
        char_start=0,
        char_end=0,
        effective_date=effective,
        score=score,
    )


def test_resolve_keeps_newest_version_of_same_clause():
    items = [
        _candidate("t@2025#005", "t", "2025.2", "第 6 条 住宿标准", date(2025, 3, 1)),
        _candidate("t@2026#005", "t", "2026.1", "第 6 条 住宿标准", date(2026, 1, 1)),
    ]
    ranked = resolve_versions(items, as_of=AS_OF)
    assert [h.chunk_id for h in ranked.hits] == ["t@2026#005"]
    assert [h.chunk_id for h in ranked.superseded] == ["t@2025#005"]


def test_resolve_follows_as_of_date():
    items = [
        _candidate("t@2025#005", "t", "2025.2", "第 6 条 住宿标准", date(2025, 3, 1)),
        _candidate("t@2026#005", "t", "2026.1", "第 6 条 住宿标准", date(2026, 1, 1)),
    ]
    ranked = resolve_versions(items, as_of=EARLY)
    assert [h.chunk_id for h in ranked.hits] == ["t@2025#005"]


def test_resolve_does_not_collapse_different_clauses():
    """回归：用 doc_key 去重的初版会把同文档的其它条款一起压掉。"""
    items = [
        _candidate("t@2026#003", "t", "2026.1", "第 4 条 审批层级", date(2026, 1, 1)),
        _candidate("t@2026#010", "t", "2026.1", "第 11 条 报销时限", date(2026, 1, 1)),
    ]
    ranked = resolve_versions(items, as_of=AS_OF)
    assert len(ranked.hits) == 2


def test_resolve_survives_clause_renumbering():
    """回归：2026 版插入新条款后，报销时限从第 10 条变成第 11 条。

    用 section_path 当对齐键会把两版当成两条不同规定，同时留在结果里，
    于是模型会把 15 个工作日和 30 个工作日都说一遍。
    """
    items = [
        _candidate("t@2025#009", "t", "2025.2", "第 10 条 报销时限", date(2025, 3, 1)),
        _candidate("t@2026#010", "t", "2026.1", "第 11 条 报销时限", date(2026, 1, 1)),
    ]
    ranked = resolve_versions(items, as_of=AS_OF)
    assert [h.chunk_id for h in ranked.hits] == ["t@2026#010"]
    assert ranked.superseded[0].chunk_id == "t@2025#009"


def test_resolve_excludes_future_versions():
    items = [_candidate("t@2027#001", "t", "2027.1", "第 1 条 目的", date(2027, 1, 1))]
    ranked = resolve_versions(items, as_of=AS_OF)
    assert ranked.hits == []
    # 回归：未来版本曾被塞进 superseded，以"历史版本"的身份误导用户
    assert ranked.superseded == []


def test_resolve_never_returns_an_expired_document_as_current():
    """回归：superseded_date 存了不查。

    只召回到已废止的旧版（用户问的词只出现在旧版里）时，它不能作为现行规定返回；
    应进 superseded，由上层决定如何提示"该口径已废止"。"""
    items = [_candidate("t@2025#003", "t", "2025.2", "第 4 条 审批层级", date(2025, 3, 1))]
    items[0].superseded_date = date(2025, 12, 31)
    ranked = resolve_versions(items, as_of=AS_OF)
    assert ranked.hits == []
    assert [h.chunk_id for h in ranked.superseded] == ["t@2025#003"]


def test_resolve_treats_superseded_date_on_the_boundary_as_today():
    item = _candidate("t@2025#003", "t", "2025.2", "第 4 条 审批层级", date(2025, 3, 1))
    item.superseded_date = AS_OF
    assert [h.chunk_id for h in resolve_versions([item], as_of=AS_OF).hits] == ["t@2025#003"]


def test_align_superseded_drops_unrelated_history():
    """回归：top_k 只截 hits，superseded 曾保留全部召回候选里的淘汰项。"""
    hits = [_candidate("t@2026#003", "t", "2026.1", "第 4 条 审批层级", date(2026, 1, 1))]
    superseded = [
        _candidate("t@2025#003", "t", "2025.2", "第 4 条 审批层级", date(2025, 3, 1)),
        _candidate("t@2025#010", "t", "2025.2", "第 10 条 报销时限", date(2025, 3, 1)),
    ]
    kept = align_superseded(hits, superseded)
    assert [item.chunk_id for item in kept] == ["t@2025#003"]


def test_or_query_is_disjunctive_and_escaped():
    """回归：plainto_tsquery 把 token 全部 AND，中文二元组必然 0 命中。"""
    text = to_or_tsquery(["生产", "环境", "长多", "少天"])
    assert text == "生产 | 环境 | 长多 | 少天"
    # 操作符与空白必须被剥掉，否则 to_tsquery 语法错误
    assert to_or_tsquery(["a&b", "c|d", "  "]) == "ab | cd"
    assert to_or_tsquery(["", "  "]) == ""


def test_every_eval_query_has_a_nonempty_or_query():
    here = Path(__file__).resolve().parents[1]
    payload = json.loads((here / "eval" / "rag_cases.json").read_text(encoding="utf-8"))
    for case in payload["cases"]:
        assert to_or_tsquery(tokenize(case["query"])), case["id"]


def test_eval_queries_share_at_least_one_token_with_eligible_corpus(corpus):
    chunks, _ = corpus
    chunks = with_context_prefixes(chunks)
    here = Path(__file__).resolve().parents[1]
    payload = json.loads((here / "eval" / "rag_cases.json").read_text(encoding="utf-8"))
    case_ids = set()
    for case in payload["cases"]:
        assert case["id"] not in case_ids
        case_ids.add(case["id"])
        prepared = prepare_eval_query(case, payload["as_of"])
        eligible = {
            c.chunk_id: c
            for c in chunks
            if c.effective_date <= prepared.as_of
            and (prepared.doc_keys is None or c.doc_key in prepared.doc_keys)
        }
        assert set(case["expect"] + case.get("superseded_expect", [])) <= eligible.keys()
        vocabulary = set().union(*(set(tokenize(index_text(c))) for c in eligible.values()))
        assert any(set(tokenize(query)) & vocabulary for query in prepared.queries), case["id"]


@pytest.mark.parametrize(
    "query, history, expected",
    [
        ("超了呢？", "软件采购金额多少需要财务签字？", True),
        ("跨部门呢？", ["较早的话题", "软件席位代办需要什么权限？"], True),
        ("实习生呢？", "账号权限有效期是多久？", True),
        ("这款超过 5000 元怎么办？", "CAD-X 的软件采购审批制度是什么？", True),
        ("退款期限？", "软件席位怎么采购？", False),
        ("跨部门呢？", ["软件采购金额怎么审批？", "今天下雨吗？"], False),
        ("这款怎么处理？", "这款软件多少钱？", False),
        ("这款库存还有吗？", "软件采购金额怎么审批？", False),
        ("这款多少钱？", "软件采购金额怎么审批？", False),
        ("超了呢？", "软件采购金额怎么审批？同时能退吗？", False),
        ("这款超了呢？另外要审批吗？", "采购金额怎么审批？", False),
    ],
)
def test_rewrite_only_uses_recent_eligible_anchor(query, history, expected):
    rewritten = rewrite_policy_query(query, history)
    assert (rewritten is not None) == expected
    if expected:
        assert needs_coreference_rewrite(query)
        assert rewritten.endswith(query)


def test_rewrite_retrieves_when_the_raw_query_has_no_scope_terms(corpus):
    chunks, _ = corpus
    cases = {
        "query": "超了呢？",
        "history": "软件采购金额分级？",
        "doc_keys": ["procurement-seat"],
        "as_of": "2026-11-01",
    }
    prepared = prepare_eval_query(cases, "2026-04-01")
    index = OfflineIndex(with_context_prefixes(chunks))
    assert not index.search(prepared.query, as_of=prepared.as_of, doc_keys=prepared.doc_keys).hits
    ranked = index.search(
        prepared.query,
        as_of=prepared.as_of,
        doc_keys=prepared.doc_keys,
        extra_queries=(*prepared.extra_queries, "invalidextrarewrite"),
    )
    assert ranked.hits[0].chunk_id == "procurement-seat@2026.3#002"
    assert set(ranked.routes) == {"text_rewrite_1"}
    assert not index.search(prepared.query, doc_keys=[], extra_queries=prepared.extra_queries).hits


def test_prefix_backfill_is_idempotent_and_preserves_quotes(corpus):
    chunks, _ = corpus
    key = chunks[0].chunk_id
    prefixed = with_context_prefixes(chunks)
    supplied = {key: "searchonlymapping"}
    mapped = with_context_prefixes(prefixed, supplied)
    assert mapped == with_context_prefixes(mapped, supplied)
    assert chunks[0].context_prefix == ""
    assert mapped[0].context_prefix == "searchonlymapping"
    assert mapped[0].text == chunks[0].text
    assert mapped[0].char_start == chunks[0].char_start
    assert mapped[0].char_end == chunks[0].char_end
    result = OfflineIndex(mapped).search("searchonlymapping", as_of=AS_OF)
    assert [hit.chunk_id for hit in result.hits] == [key]
    assert "searchonlymapping" not in result.as_context()


@pytest.mark.parametrize("with_vector", [False, True])
def test_lexical_floor_rejects_unrelated_neighbours(corpus, with_vector):
    chunks, _ = corpus
    index = OfflineIndex(with_context_prefixes(chunks), HashingEmbedder() if with_vector else None)
    day = date(2026, 11, 2)
    for query in ("月球轨道舱花卉摆放制度", "海洋水族馆珊瑚饲养制度", "z", "z" * 200):
        for scope in (None, ["procurement-seat"]):
            ranked = index.search(query, doc_keys=scope, with_vector=with_vector, as_of=day)
            assert not ranked.hits, (query, scope)
            if with_vector:
                assert ranked.routes["vector"] > 0
    assert index.search("实习生账号有效期", with_vector=with_vector, as_of=day).hits


def test_section_key_strips_clause_number():
    assert section_key_of("第 12 条 操作留痕") == "操作留痕"
    assert section_key_of("第五章 报销") == "第五章 报销"


# ---------------------------------------------------------------- embedder
def test_hashing_embedder_is_deterministic_and_normalised():
    same = HashingEmbedder().embed(["住宿标准 600 元"])[0]
    assert same == HashingEmbedder().embed(["住宿标准 600 元"])[0]
    assert abs(sum(v * v for v in same) - 1.0) < 1e-6


def test_hashing_embedder_prefers_shared_tokens():
    embedder = HashingEmbedder()
    query, close, far = embedder.embed(
        ["住宿标准 上限", "住宿标准 上限 600 元", "离职当天账号停用"]
    )
    assert cosine(query, close) > cosine(query, far)


# ----------------------------------------------------------------- offline
def test_offline_index_finds_expected_chunk(corpus):
    chunks, _ = corpus
    index = OfflineIndex(chunks, HashingEmbedder())
    ranked = index.search("生产环境权限最长多少天", top_k=5, as_of=AS_OF)
    assert "access-control@2026.1#006" in [h.chunk_id for h in ranked.hits]


def test_offline_index_version_conflict_goes_to_superseded(corpus):
    chunks, _ = corpus
    index = OfflineIndex(with_context_prefixes(chunks), HashingEmbedder())
    ranked = index.search("去上海出差住宿一晚最多能报多少", top_k=5, as_of=AS_OF)
    ids = [h.chunk_id for h in ranked.hits]
    assert "travel-expense@2026.1#005" in ids
    assert "travel-expense@2026.1#005" not in [
        h.chunk_id for h in ranked.superseded if h.version == "2026.1"
    ]


def test_offline_index_text_only_still_works(corpus):
    chunks, _ = corpus
    ranked = OfflineIndex(chunks, None).search("报销时限", top_k=5, as_of=AS_OF)
    assert ranked.hits
    assert all("2026.1" in h.chunk_id for h in ranked.hits)


# ---------------------------------------------------------------- citations
@pytest.fixture(scope="module")
def lodging_chunk(corpus):
    chunks, _ = corpus
    return next(c for c in chunks if c.chunk_id == "travel-expense@2026.1#005")


def test_real_quote_verifies_and_returns_offsets(lodging_chunk):
    quote = "超出部分由员工自理，特殊情况须事前书面说明并经部门负责人批准"
    verdict = verify_citation(lodging_chunk, quote)
    assert verdict.status == "ok"
    assert (
        lodging_chunk.text[
            verdict.char_start - lodging_chunk.char_start : verdict.char_end
            - lodging_chunk.char_start
        ]
        == quote
    )


def test_fabricated_number_is_rejected(lodging_chunk):
    verdict = verify_citation(lodging_chunk, "一线城市住宿上限 999 元，凭票实报实销")
    assert verdict.status == "quote_not_found"


def test_whitespace_and_punctuation_width_tolerated(lodging_chunk):
    """全角括号/冒号/数字混用、多余空格与换行不应导致误杀。

    注意这里**只改宽度不改字符**：顿号「、」不是半角逗号的宽度变体，
    把它换成「,」属于改写语义，校验器应当拒绝。见下一个用例。
    """
    quote = "一线城市(北京、上海、广州、深圳): 上限 600 元\n"
    assert verify_citation(lodging_chunk, quote).status == "ok"


def test_reworded_punctuation_is_not_accepted(lodging_chunk):
    """把顿号换成逗号是改写，不是排版差异——必须判为找不到。"""
    quote = "一线城市（北京,上海,广州,深圳）：上限 600 元。"
    assert verify_citation(lodging_chunk, quote).status == "quote_not_found"


def test_short_quote_is_not_a_citation(lodging_chunk):
    assert verify_citation(lodging_chunk, "上限").status == "quote_too_short"


def test_check_answer_rejects_unknown_index(lodging_chunk):
    report = check_answer("按 [1] 规定，另见 [9]。", {1: lodging_chunk})
    assert not report.ok
    assert [v.status for v in report.verdicts] == ["ok", "unknown_chunk"]


def test_check_answer_checks_every_quote(lodging_chunk):
    report = check_answer(
        "[1][1]",
        {1: lodging_chunk},
        {1: "一线城市（北京、上海、广州、深圳）：上限 600 元"},
    )
    assert report.ok and report.valid_ratio == 1.0
