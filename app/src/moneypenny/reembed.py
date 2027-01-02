"""Replace stored dense vectors. Does not prefix queries and does not clear a miss."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from moneypenny.db.store import Database

EmbedFn = Callable[[list[str]], Awaitable[list[list[float]] | None]]


async def reembed_stored(db: Database, embed: EmbedFn, *, batch: int = 16) -> dict[str, int]:
    """Re-embed every stored row. A batch that does not return stays on its old vector."""
    rows = db.list_embedding_rows()
    updated = 0
    skipped = 0
    size = max(1, batch)
    for start in range(0, len(rows), size):
        chunk = rows[start : start + size]
        vecs = await embed([text for _, _, text in chunk])
        if not vecs or len(vecs) != len(chunk):
            skipped += len(chunk)
            continue
        for (kind, row_id, _), vec in zip(chunk, vecs, strict=True):
            if vec and db.replace_embedding(kind, row_id, vec):
                updated += 1
            else:
                skipped += 1
    return {"seen": len(rows), "updated": updated, "skipped": skipped}
