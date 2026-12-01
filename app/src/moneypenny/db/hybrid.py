"""Hybrid search primitives: SQLite FTS5 BM25 + dense float32 cosine + RRF merge."""

from __future__ import annotations

import re
from dataclasses import dataclass

import numpy as np


@dataclass(slots=True)
class HybridHit:
    row_id: int
    score: float
    bm25_rank: int | None
    vec_rank: int | None
    payload: dict


def pack_vector(vec: list[float] | np.ndarray | None) -> tuple[bytes | None, int]:
    if vec is None:
        return None, 0
    arr = np.asarray(vec, dtype=np.float32)
    if arr.ndim != 1 or arr.size == 0:
        return None, 0
    norm = float(np.linalg.norm(arr))
    if norm > 0.0:
        arr = arr / norm
    return arr.tobytes(), int(arr.size)


def unpack_vector(blob: bytes | None, dim: int) -> np.ndarray | None:
    if not blob or dim <= 0:
        return None
    arr = np.frombuffer(blob, dtype=np.float32)
    if arr.size != dim:
        return None
    return arr


_FTS_WORD_RE = re.compile(r"[A-Za-z0-9_]+")


def sanitize_fts_query(query: str) -> str:
    """Turn arbitrary user text into a safe FTS5 OR-query without syntax errors."""
    tokens = _FTS_WORD_RE.findall(query)
    if not tokens:
        return ""
    # Quote each token to prevent FTS5 operator injection (AND/OR/NOT/NEAR/:/*).
    seen: list[str] = []
    for tok in tokens:
        low = tok.lower()
        if low not in seen:
            seen.append(low)
        if len(seen) >= 16:
            break
    return " OR ".join(f'"{t}"' for t in seen)


def cosine_top_k(
    query_vec: list[float] | np.ndarray,
    candidates: list[tuple[int, bytes | None, int]],
    top_k: int,
) -> list[tuple[int, float]]:
    """Compute exact normalized cosine similarity over candidate float32 blobs."""
    q = np.asarray(query_vec, dtype=np.float32)
    if q.ndim != 1 or q.size == 0:
        return []
    q_norm = float(np.linalg.norm(q))
    if q_norm == 0.0:
        return []
    q = q / q_norm
    dim = int(q.size)

    ids: list[int] = []
    vecs: list[np.ndarray] = []
    for row_id, blob, c_dim in candidates:
        if c_dim != dim or not blob:
            continue
        arr = unpack_vector(blob, c_dim)
        if arr is not None:
            ids.append(row_id)
            vecs.append(arr)
    if not vecs:
        return []

    mat = np.vstack(vecs)  # (N, D), already unit-normalized on insert
    # Re-normalize defensively in case an external blob wasn't normalized
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms = np.where(norms == 0.0, 1.0, norms)
    scores = (mat / norms) @ q

    k = min(top_k, len(ids))
    if k <= 0:
        return []
    top_idx = np.argsort(scores)[::-1][:k]
    return [(ids[int(i)], float(scores[int(i)])) for i in top_idx]


def rrf_merge(
    bm25_ids: list[int],
    vec_ids: list[int],
    payloads: dict[int, dict],
    *,
    rrf_k: int = 60,
    limit: int = 8,
) -> list[HybridHit]:
    """Reciprocal Rank Fusion over BM25 and dense-vector rankings."""
    bm25_pos = {rid: idx + 1 for idx, rid in enumerate(bm25_ids)}
    vec_pos = {rid: idx + 1 for idx, rid in enumerate(vec_ids)}
    all_ids = set(bm25_pos) | set(vec_pos)

    hits: list[HybridHit] = []
    for rid in all_ids:
        if rid not in payloads:
            continue
        score = 0.0
        b_rank = bm25_pos.get(rid)
        v_rank = vec_pos.get(rid)
        if b_rank is not None:
            score += 1.0 / (rrf_k + b_rank)
        if v_rank is not None:
            score += 1.0 / (rrf_k + v_rank)
        hits.append(
            HybridHit(
                row_id=rid,
                score=score,
                bm25_rank=b_rank,
                vec_rank=v_rank,
                payload=payloads[rid],
            )
        )

    hits.sort(key=lambda h: (-h.score, h.row_id))
    return hits[:limit]
