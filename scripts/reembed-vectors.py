#!/usr/bin/env python3
"""Replace stored vectors with the resident embedder.

Documents, memories, and KG facts are sent as raw text. Search queries are
not in this database. A row whose new vector does not arrive keeps its old
one. This does not start llama-server.

    uv run --project app python scripts/reembed-vectors.py --db data/moneypenny.db
"""

from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path

import httpx

from moneypenny.db.store import Database
from moneypenny.reembed import reembed_stored


async def _embed(client: httpx.AsyncClient, url: str, model: str, texts: list[str]) -> list[list[float]] | None:
    response = await client.post(
        f"{url.rstrip('/')}/embeddings",
        json={"model": model, "input": texts},
        timeout=60.0,
    )
    if response.status_code != 200:
        return None
    data = response.json().get("data") or []
    data.sort(key=lambda item: int(item.get("index", 0)))
    vectors = [list(item["embedding"]) for item in data if "embedding" in item]
    return vectors if len(vectors) == len(texts) else None


def main() -> None:
    parser = argparse.ArgumentParser(description="Re-embed stored doctrine, memory, and KG rows.")
    parser.add_argument("--db", default=os.environ.get("DATA_DIR", "./data") + "/moneypenny.db")
    parser.add_argument("--url", default="http://127.0.0.1:8081/v1")
    parser.add_argument("--model", default="Qwen3-Embedding-0.6B-Q8_0")
    args = parser.parse_args()
    db_path = Path(args.db)
    if args.db == os.environ.get("DATA_DIR", "./data") + "/moneypenny.db":
        data_dir = Path(os.environ.get("DATA_DIR", "./data"))
        db_path = data_dir / "moneypenny.db"

    async def run() -> dict[str, int]:
        db = Database(db_path)
        try:
            async with httpx.AsyncClient() as client:
                return await reembed_stored(
                    db,
                    lambda texts: _embed(client, args.url, args.model, texts),
                )
        finally:
            db.close()

    counts = asyncio.run(run())
    print(f"seen={counts['seen']} updated={counts['updated']} skipped={counts['skipped']}")
    if counts["skipped"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
