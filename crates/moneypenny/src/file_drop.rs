// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Co-located TS6 disk file-drop poller (`TS6_FILES_DIR`).
//!
//! Scans `<TS6_FILES_DIR>/virtualserver_<sid>/channel_<cid>/` for the
//! `moneypenny-drop` channel, ingesting `.md`/`.txt` files into doctrine RAG
//! and audio files into the local music library.

use std::path::{Path, PathBuf};
use std::sync::{Arc, RwLock};
use std::time::{Duration, UNIX_EPOCH};

use mp_config::BotConfig;
use mp_db::{Database, FILE_DROP_CHANNEL_NAME};
use mp_music::MusicStation;
use mp_rag::{DoctrineStore, RagRuntime, ingest_doctrine_doc};
use mp_ts::TsSessionExt;
use tracing::{debug, info, warn};

const MAX_WALK_DEPTH: usize = 8;
const MAX_TEXT_BYTES: u64 = 15 * 1024 * 1024;
const MAX_AUDIO_BYTES: u64 = 250 * 1024 * 1024;
const AUDIO_EXTS: &[&str] = &[
    ".mp3", ".flac", ".wav", ".ogg", ".m4a", ".aac", ".wma", ".opus",
];

#[derive(Debug, Clone)]
pub struct DropEntry {
    pub rel: String,
    pub path: PathBuf,
    pub size: u64,
    pub mtime_sec: u64,
}

pub fn scan_channel_dir(root: &Path) -> Vec<DropEntry> {
    let Ok(canon_root) = std::fs::canonicalize(root) else {
        return Vec::new();
    };
    let mut out = Vec::new();
    walk_recursive(&canon_root, &canon_root, 0, &mut out);
    out
}

fn walk_recursive(root: &Path, dir: &Path, depth: usize, out: &mut Vec<DropEntry>) {
    if depth > MAX_WALK_DEPTH {
        return;
    }
    let Ok(entries) = std::fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        let Ok(meta) = std::fs::symlink_metadata(&path) else {
            continue;
        };
        if meta.file_type().is_symlink() {
            continue;
        }
        let Ok(canon) = std::fs::canonicalize(&path) else {
            continue;
        };
        if !canon.starts_with(root) {
            continue;
        }
        if meta.is_dir() {
            walk_recursive(root, &canon, depth + 1, out);
        } else if meta.is_file() {
            let Ok(rel_path) = canon.strip_prefix(root) else {
                continue;
            };
            let rel = rel_path.to_string_lossy().replace('\\', "/");
            if rel.is_empty() || rel.starts_with('.') {
                continue;
            }
            let mtime_sec = meta
                .modified()
                .ok()
                .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                .map(|d| d.as_secs())
                .unwrap_or(0);
            out.push(DropEntry {
                rel,
                path: canon,
                size: meta.len(),
                mtime_sec,
            });
        }
    }
}

pub async fn ingest_dir_once(
    channel_dir: &Path,
    db: &Database,
    station: &MusicStation,
    rag: Option<&RagRuntime>,
) -> usize {
    let entries = scan_channel_dir(channel_dir);
    let mut processed = 0usize;
    for entry in entries {
        let key = format!("{}:{}:{}", entry.rel, entry.size, entry.mtime_sec);
        if db.file_drop().has_key(&key) {
            continue;
        }
        let file_name = entry
            .path
            .file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .unwrap_or_else(|| entry.rel.clone());
        let ext = entry
            .path
            .extension()
            .map(|e| format!(".{}", e.to_string_lossy().to_ascii_lowercase()))
            .unwrap_or_default();

        if ext == ".md" || ext == ".txt" {
            if entry.size > MAX_TEXT_BYTES {
                let _ = db
                    .file_drop()
                    .record(&key, &file_name, "doctrine", "skipped: file exceeds 2 MiB");
                continue;
            }
            let Some(rag) = rag else {
                let _ = db
                    .file_drop()
                    .record(&key, &file_name, "doctrine", "skipped: RAG unavailable");
                continue;
            };
            let raw_name = if ext == ".txt" {
                format!("{}.md", file_name.trim_end_matches(&ext))
            } else {
                file_name.clone()
            };
            let normalized = DoctrineStore::normalize_source(&raw_name);
            let Some(source) = rag.doctrine.safe_name(&normalized) else {
                let _ = db
                    .file_drop()
                    .record(&key, &file_name, "doctrine", "skipped: unsafe filename");
                continue;
            };
            match std::fs::read_to_string(&entry.path) {
                Ok(text) if !text.trim().is_empty() => {
                    match ingest_doctrine_doc(&rag.retrieval, &rag.doctrine, &source, &text).await {
                        Ok(res) => {
                            let summary = format!("indexed ({} chunks)", res.chunks);
                            info!(file = %file_name, source = %source, chunks = res.chunks, "file-drop doctrine ingested");
                            let _ = db
                                .file_drop()
                                .record(&key, &file_name, "doctrine", &summary);
                            processed += 1;
                        }
                        Err(e) => {
                            warn!(file = %file_name, error = %e, "file-drop doctrine ingest failed");
                            let _ = db.file_drop().record(
                                &key,
                                &file_name,
                                "doctrine",
                                &format!("error: {e}"),
                            );
                        }
                    }
                }
                Ok(_) => {
                    let _ = db
                        .file_drop()
                        .record(&key, &file_name, "doctrine", "skipped: empty file");
                }
                Err(e) => {
                    let _ = db.file_drop().record(
                        &key,
                        &file_name,
                        "doctrine",
                        &format!("error: {e}"),
                    );
                }
            }
        } else if AUDIO_EXTS.contains(&ext.as_str()) {
            if entry.size > MAX_AUDIO_BYTES {
                let _ = db
                    .file_drop()
                    .record(&key, &file_name, "music", "skipped: file exceeds 40 MiB");
                continue;
            }
            match std::fs::read(&entry.path) {
                Ok(bytes) => match station.local.upload_song(&file_name, &bytes) {
                    Ok(track) => {
                        let summary = format!("added ({})", track.title);
                        info!(file = %file_name, title = %track.title, "file-drop audio ingested");
                        let _ = db.file_drop().record(&key, &file_name, "music", &summary);
                        processed += 1;
                    }
                    Err(e) => {
                        warn!(file = %file_name, error = %e, "file-drop audio upload failed");
                        let _ = db
                            .file_drop()
                            .record(&key, &file_name, "music", &format!("error: {e}"));
                    }
                },
                Err(e) => {
                    let _ = db
                        .file_drop()
                        .record(&key, &file_name, "music", &format!("error: {e}"));
                }
            }
        } else {
            let _ = db
                .file_drop()
                .record(&key, &file_name, "other", "skipped: unsupported format");
        }
    }
    processed
}

pub fn spawn_file_drop_poller<S: TsSessionExt + Send + Sync + 'static>(
    session: Arc<S>,
    db: Arc<Database>,
    station: Arc<MusicStation>,
    rag: Option<Arc<RagRuntime>>,
    live_config: Arc<RwLock<BotConfig>>,
    shutdown: mp_http::CancellationToken,
) {
    let files_dir = std::env::var("TS6_FILES_DIR")
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty());
    let Some(files_dir) = files_dir else {
        return;
    };
    let sid_raw = std::env::var("TS6_VIRTUAL_SERVER_ID").unwrap_or_else(|_| "1".into());
    let sid = if !sid_raw.is_empty() && sid_raw.chars().all(|c| c.is_ascii_digit()) {
        sid_raw
    } else {
        "1".into()
    };
    let files_root = PathBuf::from(files_dir).join(format!("virtualserver_{sid}"));
    info!(dir = %files_root.display(), channel = FILE_DROP_CHANNEL_NAME, "file-drop poller armed");

    tokio::spawn(async move {
        let mut cached_cid: Option<u64> = None;
        loop {
            let (enabled, poll_sec) = {
                let cfg = live_config.read().expect("cfg");
                (cfg.file_drop_enabled, cfg.file_drop_poll_sec.clamp(5, 3600))
            };
            let wait = if enabled {
                Duration::from_secs(poll_sec)
            } else {
                Duration::from_secs(10)
            };
            tokio::select! {
                _ = shutdown.cancelled() => {
                    break;
                }
                _ = tokio::time::sleep(wait) => {}
            }
            if !enabled || !session.is_connected() {
                continue;
            }
            if cached_cid.is_none() {
                cached_cid = session
                    .resolve_channel_id_by_name(FILE_DROP_CHANNEL_NAME)
                    .await;
            }
            let Some(cid) = cached_cid else {
                debug!(channel = FILE_DROP_CHANNEL_NAME, "file-drop channel not found yet");
                continue;
            };
            let channel_dir = files_root.join(format!("channel_{cid}"));
            if !channel_dir.is_dir() {
                continue;
            }
            let n = ingest_dir_once(&channel_dir, &db, &station, rag.as_deref()).await;
            if n > 0 {
                info!(ingested = n, dir = %channel_dir.display(), "file-drop pass complete");
            }
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;
    use mp_rag::{Embedder, MemoryVectorStore, RetrievalStore, VectorStore};

    #[tokio::test]
    async fn ingests_doctrine_and_audio_once_and_blocks_symlink_escape() {
        let base = std::env::temp_dir().join(format!(
            "mp-file-drop-test-{}",
            std::time::SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let drop_dir = base.join("drop");
        let outside_dir = base.join("outside");
        let music_dir = base.join("music");
        let data_dir = base.join("data");
        std::fs::create_dir_all(&drop_dir).unwrap();
        std::fs::create_dir_all(&outside_dir).unwrap();
        std::fs::create_dir_all(&music_dir).unwrap();
        std::fs::create_dir_all(&data_dir).unwrap();

        std::fs::write(drop_dir.join("briefing.md"), "# Fleet Ops\nStay on comms.\n").unwrap();
        std::fs::write(drop_dir.join("theme.mp3"), b"ID3fakeaudio").unwrap();
        let secret = outside_dir.join("secret.md");
        std::fs::write(&secret, "TOP SECRET OUTSIDE").unwrap();
        #[cfg(unix)]
        let _ = std::os::unix::fs::symlink(&secret, drop_dir.join("escape.md"));

        let db = Arc::new(Database::open_in_memory().unwrap());
        let station = MusicStation::new(&music_dir, None);
        let retrieval = Arc::new(RetrievalStore::new(
            Embedder::Hash { dim: 16 },
            VectorStore::Memory(MemoryVectorStore::new()),
            "drop-test".into(),
            4,
        ));
        let doctrine = Arc::new(DoctrineStore::new(Arc::clone(&db), &data_dir).unwrap());
        let rag = RagRuntime::new(retrieval, doctrine, true, true, 4);

        let first = ingest_dir_once(&drop_dir, &db, &station, Some(&rag)).await;
        assert_eq!(first, 2, "expected 1 doctrine + 1 audio; symlink must be skipped");
        assert!(rag.doctrine.read_file("briefing.md").is_some());
        assert!(rag.doctrine.read_file("escape.md").is_none());
        assert_eq!(station.local.track_count(), 1);

        // Second pass must be a no-op (seen-set dedupe).
        let second = ingest_dir_once(&drop_dir, &db, &station, Some(&rag)).await;
        assert_eq!(second, 0);

        let _ = std::fs::remove_dir_all(base);
    }
}
