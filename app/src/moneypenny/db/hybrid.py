"""Hybrid search primitives: SQLite FTS5 BM25 + float16/float32 cosine + RRF merge."""

from __future__ import annotations

import datetime
import re
from dataclasses import dataclass
from typing import Any

import numpy as np


@dataclass(slots=True)
class HybridHit:
    row_id: int
    score: float
    bm25_rank: int | None
    vec_rank: int | None
    payload: dict


def is_temporally_valid(
    valid_from: str | None,
    valid_until: str | None,
    ref_date: str | None = None,
) -> bool:
    """Evaluate ISO-8601 date/timestamp validity bounds (`YYYY-MM-DD...`)."""
    today = (ref_date or datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d"))[:10]
    if valid_from and valid_from.strip():
        vf = valid_from.strip()[:10]
        if len(vf) == 10 and vf > today:
            return False
    if valid_until and valid_until.strip():
        vu = valid_until.strip()[:10]
        if len(vu) == 10 and vu < today:
            return False
    return True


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


class Float16VectorCache:
    """Contiguous normalized `(N, D)` float16 matrix cache keyed by embedding dimension (`O2`)."""

    def __init__(self) -> None:
        # dim -> (row_ids_int64, normalized_f16_matrix, metadata_tuples)
        self._by_dim: dict[int, tuple[np.ndarray, np.ndarray, list[Any]]] | None = None

    @property
    def built(self) -> bool:
        return self._by_dim is not None

    def invalidate(self) -> None:
        self._by_dim = None

    def build(self, rows: list[tuple[int, bytes | None, int, Any]]) -> None:
        buckets: dict[int, tuple[list[int], list[np.ndarray], list[Any]]] = {}
        for row_id, blob, dim, meta in rows:
            arr = unpack_vector(blob, dim)
            if arr is None:
                continue
            norm = float(np.linalg.norm(arr))
            if norm > 0.0:
                arr = arr / norm
            ids, vecs, metas = buckets.setdefault(dim, ([], [], []))
            ids.append(int(row_id))
            vecs.append(arr.astype(np.float16))
            metas.append(meta)

        built: dict[int, tuple[np.ndarray, np.ndarray, list[Any]]] = {}
        for dim, (ids, vecs, metas) in buckets.items():
            if vecs:
                built[dim] = (np.asarray(ids, dtype=np.int64), np.vstack(vecs), metas)
        self._by_dim = built

    def top_k(
        self,
        query_vec: list[float] | np.ndarray,
        top_k: int,
        predicate: Any | None = None,
    ) -> list[tuple[int, float]]:
        if not self._by_dim or top_k <= 0:
            return []
        q = np.asarray(query_vec, dtype=np.float32)
        if q.ndim != 1 or q.size == 0:
            return []
        q_norm = float(np.linalg.norm(q))
        if q_norm == 0.0:
            return []
        q = q / q_norm
        entry = self._by_dim.get(int(q.size))
        if entry is None:
            return []
        ids, mat_f16, metas = entry
        if predicate is not None:
            mask = np.fromiter((bool(predicate(m)) for m in metas), dtype=bool, count=len(metas))
            if not np.any(mask):
                return []
            ids = ids[mask]
            mat_f16 = mat_f16[mask]
        if ids.size == 0:
            return []
        scores = mat_f16.astype(np.float32) @ q
        k = min(top_k, int(ids.size))
        top_idx = np.argsort(scores)[::-1][:k]
        return [(int(ids[int(i)]), float(scores[int(i)])) for i in top_idx]


_FTS_WORD_RE = re.compile(r"[A-Za-z0-9_]+")


def sanitize_fts_query(query: str) -> str:
    """Turn arbitrary user text into a safe FTS5 OR-query without syntax errors."""
    tokens = _FTS_WORD_RE.findall(query)
    if not tokens:
        return ""
    # Skip uppercase FTS operators before folding ordinary search terms.
    seen: list[str] = []
    for tok in tokens:
        if tok in {"AND", "OR", "NOT", "NEAR"}:
            continue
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
