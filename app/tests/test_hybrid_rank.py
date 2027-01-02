"""Unit tests for sanitize_fts_query, rrf_merge, and cosine_top_k."""

from __future__ import annotations

import pytest

from moneypenny.db.hybrid import (
    cosine_top_k,
    pack_vector,
    rrf_merge,
    sanitize_fts_query,
)


def test_sanitize_fts_query_strips_and_keeps_words():
    assert sanitize_fts_query("say hello AND drop") == '"say" OR "hello" OR "drop"'


def test_sanitize_fts_query_only_operators_returns_empty():
    assert sanitize_fts_query("NOT NEAR AND OR") == ""
    assert sanitize_fts_query("NOT near:*") == ""


def test_sanitize_fts_query_keeps_word_beside_punctuation():
    # Colon and star are not word characters. The word "star" is not an operator.
    assert sanitize_fts_query("NOT near:star*") == '"star"'


def test_sanitize_fts_query_dedupes_and_lowercases():
    assert sanitize_fts_query("Hello hello OR world") == '"hello" OR "world"'


def test_sanitize_fts_query_empty_and_star_returns_empty():
    assert sanitize_fts_query("") == ""
    assert sanitize_fts_query("***") == ""


def test_sanitize_fts_query_caps_at_16():
    words = [f"w{i}" for i in range(20)]
    out = sanitize_fts_query(" ".join(words))
    parts = out.split(" OR ")
    assert len(parts) == 16
    for i in range(16):
        assert parts[i] == f'"w{i}"'


def test_rrf_merge_single_bm25_hit():
    hits = rrf_merge([7], [], {7: {"t": "x"}})
    assert len(hits) == 1
    h = hits[0]
    assert h.row_id == 7
    assert h.score == pytest.approx(1.0 / 61.0)
    assert h.bm25_rank == 1
    assert h.vec_rank is None
    assert h.payload == {"t": "x"}


def test_rrf_merge_vec_only_ranked_independently():
    hits = rrf_merge([1], [2], {1: {"a": 1}, 2: {"b": 2}})
    assert hits[0].row_id == 1
    assert hits[0].score == pytest.approx(1.0 / 61.0)
    assert hits[0].bm25_rank == 1
    assert hits[0].vec_rank is None
    assert hits[1].row_id == 2
    assert hits[1].score == pytest.approx(1.0 / 61.0)
    assert hits[1].bm25_rank is None
    assert hits[1].vec_rank == 1


def test_rrf_merge_id_in_both_lists_sums_terms():
    hits = rrf_merge([7], [7], {7: {"t": "x"}})
    assert len(hits) == 1
    h = hits[0]
    assert h.score == pytest.approx(2.0 / 61.0)
    assert h.bm25_rank == 1
    assert h.vec_rank == 1


def test_rrf_merge_missing_payload_omitted():
    hits = rrf_merge([7], [7], {})
    assert hits == []


def test_cosine_top_k_exact_match():
    blob1, dim1 = pack_vector([1.0, 0.0])
    blob2, dim2 = pack_vector([0.0, 1.0])
    assert dim1 == 2 and dim2 == 2
    out = cosine_top_k([1.0, 0.0], [(1, blob1, dim1), (2, blob2, dim2)], 1)
    assert out[0][0] == 1
    assert out[0][1] == pytest.approx(1.0, abs=1e-6)


def test_cosine_top_k_zero_query_returns_empty():
    blob, dim = pack_vector([1.0, 0.0])
    assert cosine_top_k([0.0, 0.0], [(1, blob, dim)], 1) == []


def test_cosine_top_k_wrong_dim_skipped():
    blob, dim = pack_vector([1.0, 0.0])
    out = cosine_top_k([1.0, 0.0], [(1, blob, 3), (2, blob, dim)], 2)
    assert [rid for rid, _ in out] == [2]

