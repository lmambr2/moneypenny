"""Direct tests for hybrid retrieval without a server or embedding model."""

import pytest

from moneypenny.db.hybrid import cosine_top_k, pack_vector, rrf_merge, sanitize_fts_query


@pytest.mark.parametrize("text", ["", " :*()!! ", "AND OR NOT NEAR"])
def test_no_search_terms(text: str) -> None:
    assert sanitize_fts_query(text) == ""


def test_drop_operators_but_keep_words_and_first_occurrence() -> None:
    text = "Alpha AND Beta OR ALPHA NOT NEAR(gamma:delta) ORBIT"
    assert sanitize_fts_query(text) == '"alpha" OR "beta" OR "gamma" OR "delta" OR "orbit"'


def test_lowercase_words_are_search_terms() -> None:
    assert sanitize_fts_query("near OR far") == '"near" OR "far"'


def test_limit_counts_unique_terms() -> None:
    terms = [f"term{i}" for i in range(17)]
    query = " ".join(["term0", "TERM0", *terms])
    assert sanitize_fts_query(query) == " OR ".join(f'"{word}"' for word in terms[:16])


def test_rank_fusion_skips_missing_payloads_without_renumbering() -> None:
    payloads = {i: {"title": str(i)} for i in (1, 2, 3)}
    # The first BM25 result has no payload. Its rank still counts for scoring.
    hits = rrf_merge([99, 1, 2], [3, 2], payloads, rrf_k=10)
    assert [(h.row_id, h.bm25_rank, h.vec_rank) for h in hits] == [
        (2, 3, 2),
        (3, None, 1),
        (1, 2, None),
    ]
    assert [h.score for h in hits] == pytest.approx([1 / 13 + 1 / 12, 1 / 11, 1 / 12])
    assert [h.payload for h in hits] == [payloads[i] for i in (2, 3, 1)]
    assert rrf_merge([99, 1, 2], [3, 2], payloads, rrf_k=10, limit=2) == hits[:2]


def test_cosine_skips_incompatible_vectors_and_zero_query() -> None:
    candidates = [(1, *pack_vector([1, 0, 0])), (2, *pack_vector([1, 0]))]
    assert cosine_top_k([1, 0], candidates, 2) == [(2, 1.0)]
    assert cosine_top_k([0, 0], candidates, 2) == []
