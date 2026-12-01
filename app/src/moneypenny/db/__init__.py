"""SQLite persistence, hybrid FTS5+vector retrieval, and v1->v2 migration."""

from moneypenny.db.hybrid import HybridHit, pack_vector, rrf_merge, unpack_vector
from moneypenny.db.migrate_v1 import MigrationReport, migrate_v1_to_v2
from moneypenny.db.store import Database

__all__ = [
    "Database",
    "HybridHit",
    "MigrationReport",
    "migrate_v1_to_v2",
    "pack_vector",
    "rrf_merge",
    "unpack_vector",
]
