-- Canonical Moneypenny v2 SQLite schema.
-- Single-bot, single-DB: operational state + typed settings + FTS5/vector hybrid RAG & memory.

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS schema_meta (
  version INTEGER PRIMARY KEY,
  applied_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY,
  version INTEGER NOT NULL DEFAULT 1,
  data_json TEXT NOT NULL,
  updated_at INTEGER NOT NULL
);

-- ── Operator Console Auth & Audit ───────────────────────────────────────────
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY,
  username TEXT NOT NULL UNIQUE COLLATE NOCASE,
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'member',
  ts_nickname TEXT,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  csrf_token TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  expires_at INTEGER NOT NULL,
  last_seen_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at);

CREATE TABLE IF NOT EXISTS user_audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  timestamp INTEGER NOT NULL,
  actor_id TEXT,
  actor_username TEXT,
  target_user_id TEXT,
  target_username TEXT,
  action TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_user_audit_ts ON user_audit(timestamp DESC);

-- ── Music, Playlists, Ratings, Radio ────────────────────────────────────────
CREATE TABLE IF NOT EXISTS play_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  song_id TEXT NOT NULL,
  song_name TEXT NOT NULL,
  artist TEXT NOT NULL DEFAULT '',
  album TEXT NOT NULL DEFAULT '',
  platform TEXT NOT NULL,
  played_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_play_history_song ON play_history(song_id, played_at);

CREATE TABLE IF NOT EXISTS playlists (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL UNIQUE COLLATE NOCASE,
  description TEXT NOT NULL DEFAULT '',
  created_by TEXT,
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS playlist_tracks (
  playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
  position INTEGER NOT NULL,
  track_key TEXT NOT NULL,
  title TEXT NOT NULL,
  artist TEXT NOT NULL DEFAULT '',
  platform TEXT NOT NULL,
  source TEXT NOT NULL,
  PRIMARY KEY (playlist_id, position)
);

CREATE TABLE IF NOT EXISTS track_tags (
  track_key TEXT PRIMARY KEY,
  genre TEXT,
  subgenre TEXT,
  mood TEXT,
  musical_key TEXT,
  key_scale TEXT,
  bpm INTEGER,
  energy REAL,
  danceability REAL,
  bumper INTEGER NOT NULL DEFAULT 0,
  bumper_kind TEXT,
  ops_scope TEXT,
  rating_avg REAL,
  rating_count INTEGER NOT NULL DEFAULT 0,
  source TEXT,
  updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_track_tags_bumper ON track_tags(bumper);

CREATE TABLE IF NOT EXISTS track_ratings (
  track_key TEXT NOT NULL,
  rater TEXT NOT NULL,
  stars INTEGER NOT NULL CHECK(stars BETWEEN 1 AND 5),
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (track_key, rater)
);

CREATE TABLE IF NOT EXISTS yt_saved (
  video_id TEXT PRIMARY KEY,
  path TEXT NOT NULL,
  title TEXT NOT NULL,
  artist TEXT NOT NULL DEFAULT '',
  duration INTEGER,
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS playback_blacklist (
  track_key TEXT PRIMARY KEY,
  platform TEXT,
  name TEXT,
  artist TEXT,
  reason TEXT,
  created_by TEXT,
  created_at INTEGER NOT NULL
);

-- ── Rank-Gated Doctrine RAG (FTS5 + Dense Vector Hybrid) ────────────────────
CREATE TABLE IF NOT EXISTS doctrine_docs (
  source TEXT PRIMARY KEY,
  title TEXT NOT NULL DEFAULT '',
  classification TEXT NOT NULL DEFAULT 'unclassified',
  tags TEXT NOT NULL DEFAULT '',
  valid_from TEXT,
  valid_until TEXT,
  content_sha256 TEXT NOT NULL DEFAULT '',
  chunks INTEGER NOT NULL DEFAULT 0,
  bytes INTEGER NOT NULL DEFAULT 0,
  updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS doctrine_chunks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source TEXT NOT NULL REFERENCES doctrine_docs(source) ON DELETE CASCADE,
  chunk_index INTEGER NOT NULL,
  heading TEXT NOT NULL DEFAULT '',
  classification TEXT NOT NULL DEFAULT 'unclassified',
  tags TEXT NOT NULL DEFAULT '',
  valid_from TEXT,
  valid_until TEXT,
  content TEXT NOT NULL,
  embedding BLOB,
  embed_dim INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_doctrine_chunks_source ON doctrine_chunks(source);
CREATE INDEX IF NOT EXISTS idx_doctrine_chunks_class ON doctrine_chunks(classification);

CREATE VIRTUAL TABLE IF NOT EXISTS doctrine_chunks_fts USING fts5(
  heading,
  content,
  tags,
  content='doctrine_chunks',
  content_rowid='id',
  tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS doctrine_chunks_ai AFTER INSERT ON doctrine_chunks BEGIN
  INSERT INTO doctrine_chunks_fts(rowid, heading, content, tags)
  VALUES (new.id, new.heading, new.content, new.tags);
END;

CREATE TRIGGER IF NOT EXISTS doctrine_chunks_ad AFTER DELETE ON doctrine_chunks BEGIN
  INSERT INTO doctrine_chunks_fts(doctrine_chunks_fts, rowid, heading, content, tags)
  VALUES ('delete', old.id, old.heading, old.content, old.tags);
END;

CREATE TRIGGER IF NOT EXISTS doctrine_chunks_au AFTER UPDATE ON doctrine_chunks BEGIN
  INSERT INTO doctrine_chunks_fts(doctrine_chunks_fts, rowid, heading, content, tags)
  VALUES ('delete', old.id, old.heading, old.content, old.tags);
  INSERT INTO doctrine_chunks_fts(rowid, heading, content, tags)
  VALUES (new.id, new.heading, new.content, new.tags);
END;

-- ── User Memory & Temporal Knowledge Graph (FTS5 + Dense Vector Hybrid) ─────
CREATE TABLE IF NOT EXISTS user_memory (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_uid TEXT NOT NULL,
  fact TEXT NOT NULL,
  embedding BLOB,
  embed_dim INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_user_memory_uid ON user_memory(user_uid);

CREATE VIRTUAL TABLE IF NOT EXISTS user_memory_fts USING fts5(
  fact,
  content='user_memory',
  content_rowid='id',
  tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS user_memory_ai AFTER INSERT ON user_memory BEGIN
  INSERT INTO user_memory_fts(rowid, fact) VALUES (new.id, new.fact);
END;

CREATE TRIGGER IF NOT EXISTS user_memory_ad AFTER DELETE ON user_memory BEGIN
  INSERT INTO user_memory_fts(user_memory_fts, rowid, fact) VALUES ('delete', old.id, old.fact);
END;

CREATE TABLE IF NOT EXISTS kg_facts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  subject TEXT NOT NULL,
  fact TEXT NOT NULL,
  valid_from TEXT,
  valid_until TEXT,
  diary TEXT,
  created_by_uid TEXT,
  embedding BLOB,
  embed_dim INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_kg_subject ON kg_facts(subject);
CREATE INDEX IF NOT EXISTS idx_kg_created ON kg_facts(created_at DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS kg_facts_fts USING fts5(
  subject,
  fact,
  diary,
  content='kg_facts',
  content_rowid='id',
  tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS kg_facts_ai AFTER INSERT ON kg_facts BEGIN
  INSERT INTO kg_facts_fts(rowid, subject, fact, diary)
  VALUES (new.id, new.subject, new.fact, coalesce(new.diary, ''));
END;

CREATE TRIGGER IF NOT EXISTS kg_facts_ad AFTER DELETE ON kg_facts BEGIN
  INSERT INTO kg_facts_fts(kg_facts_fts, rowid, subject, fact, diary)
  VALUES ('delete', old.id, old.subject, old.fact, coalesce(old.diary, ''));
END;

-- ── Star Citizen Hangars, Economy & Work Orders ─────────────────────────────
CREATE TABLE IF NOT EXISTS hangar_profiles (
  owner_key TEXT PRIMARY KEY,
  uid TEXT,
  callsign TEXT,
  display_name TEXT,
  updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hangar_profiles_uid ON hangar_profiles(uid);
CREATE INDEX IF NOT EXISTS idx_hangar_profiles_cs ON hangar_profiles(callsign);

CREATE TABLE IF NOT EXISTS user_ships (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  owner_key TEXT NOT NULL,
  ship_id TEXT NOT NULL,
  ship_name TEXT NOT NULL,
  qty INTEGER NOT NULL DEFAULT 1,
  notes TEXT,
  catalog_matched INTEGER NOT NULL DEFAULT 0,
  updated_at INTEGER NOT NULL,
  source TEXT,
  hull_status TEXT,
  last_seen_location TEXT,
  UNIQUE(owner_key, ship_id)
);
CREATE INDEX IF NOT EXISTS idx_user_ships_owner ON user_ships(owner_key);
CREATE INDEX IF NOT EXISTS idx_user_ships_name ON user_ships(ship_name);

CREATE TABLE IF NOT EXISTS work_orders (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  item_name TEXT NOT NULL,
  qty INTEGER NOT NULL,
  lines_json TEXT NOT NULL,
  created_by TEXT,
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_work_orders_created ON work_orders(created_at DESC);

CREATE TABLE IF NOT EXISTS economy_cache (
  source TEXT NOT NULL,
  key TEXT NOT NULL,
  fetched_at INTEGER NOT NULL,
  expires_at INTEGER NOT NULL,
  bytes INTEGER NOT NULL,
  data TEXT NOT NULL,
  PRIMARY KEY (source, key)
);
CREATE INDEX IF NOT EXISTS idx_economy_cache_exp ON economy_cache(expires_at);

CREATE TABLE IF NOT EXISTS economy_terminal_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source TEXT NOT NULL,
  game_version TEXT NOT NULL,
  environment TEXT NOT NULL,
  id_terminal INTEGER NOT NULL,
  terminal_name TEXT,
  type TEXT NOT NULL,
  prices_json TEXT NOT NULL,
  screenshot_sha256 TEXT,
  captured_at INTEGER NOT NULL,
  received_at INTEGER NOT NULL,
  status TEXT NOT NULL,
  created_by TEXT,
  batch_id TEXT,
  ingest_job_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_econ_snap_status ON economy_terminal_snapshots(status, captured_at DESC);

CREATE TABLE IF NOT EXISTS economy_patch_baselines (
  kind TEXT NOT NULL,
  entity_key TEXT NOT NULL,
  patch_label TEXT NOT NULL DEFAULT '',
  payload_json TEXT NOT NULL,
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (kind, entity_key)
);

-- ── File-Drop & Roast ───────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS ingested_files (
  key TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  kind TEXT NOT NULL,
  result TEXT NOT NULL DEFAULT '',
  ingested_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS roast_quotes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_uid TEXT NOT NULL,
  user_name TEXT NOT NULL,
  text TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  score INTEGER,
  reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_roast_quotes_score ON roast_quotes(score);

CREATE TABLE IF NOT EXISTS roast_optout (
  user_uid TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS roast_meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- ── Vision OCR Ingest (additive; idempotent) ───────────────────────────────

CREATE TABLE IF NOT EXISTS ingest_jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id TEXT,
  owner_key TEXT NOT NULL,
  source_channel TEXT,
  file_path TEXT NOT NULL,
  screenshot_sha256 TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'PENDING',
  detected_kind TEXT,
  environment TEXT,
  classifier_conf REAL,
  flags_json TEXT,
  raw_json TEXT,
  canonical_json TEXT,
  error_message TEXT,
  reviewed_by TEXT,
  reviewed_at TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX IF NOT EXISTS idx_ingest_jobs_status ON ingest_jobs(status);
CREATE INDEX IF NOT EXISTS idx_ingest_jobs_sha ON ingest_jobs(screenshot_sha256);
CREATE INDEX IF NOT EXISTS idx_ingest_jobs_batch ON ingest_jobs(batch_id);

CREATE TABLE IF NOT EXISTS logistics_jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_type TEXT NOT NULL,
  title TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'OPEN',
  priority TEXT NOT NULL DEFAULT 'NORMAL',
  work_order_id INTEGER,
  ingest_job_id INTEGER,
  commodity TEXT,
  qty_scu REAL,
  origin_terminal TEXT,
  destination_terminal TEXT,
  payout_auec REAL,
  min_cargo_scu INTEGER,
  max_box_size_scu REAL,
  notes TEXT,
  created_by TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX IF NOT EXISTS idx_logistics_jobs_ingest ON logistics_jobs(ingest_job_id);
