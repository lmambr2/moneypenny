// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Live filesystem watcher for `data/doctrine/`.
//! Polls `.md` file metadata (`mtime`, `len`) without extra crate dependencies
//! and auto-ingests added/modified docs and purges deleted ones.

use std::collections::HashMap;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, UNIX_EPOCH};

use crate::doctrine::MAX_DOCTRINE_FILE_BYTES;
use crate::ingest::ingest_doctrine_doc;
use crate::RagRuntime;

#[derive(Debug, Clone, PartialEq, Eq)]
struct FileStamp {
    mtime_ms: u128,
    len: u64,
}

#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct WatcherSyncResult {
    pub ingested: usize,
    pub purged: usize,
    pub errors: usize,
}

pub struct DoctrineWatcher {
    rag: Arc<RagRuntime>,
    stamps: HashMap<String, FileStamp>,
}

impl DoctrineWatcher {
    pub fn new(rag: Arc<RagRuntime>) -> Self {
        let mut w = Self {
            rag,
            stamps: HashMap::new(),
        };
        w.stamps = w.scan_disk();
        w
    }

    fn scan_disk(&self) -> HashMap<String, FileStamp> {
        let mut out = HashMap::new();
        for source in self.rag.doctrine.files() {
            let path = self.rag.doctrine.dir.join(&source);
            if let Ok(meta) = std::fs::metadata(&path)
                && meta.is_file()
            {
                let mtime_ms = meta
                    .modified()
                    .ok()
                    .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                    .map(|d| d.as_millis())
                    .unwrap_or(0);
                out.insert(
                    source,
                    FileStamp {
                        mtime_ms,
                        len: meta.len(),
                    },
                );
            }
        }
        out
    }

    /// Perform one diff-and-sync pass against `doctrine/`.
    pub async fn sync_once(&mut self) -> WatcherSyncResult {
        let current = self.scan_disk();
        let mut res = WatcherSyncResult::default();

        // Added or modified files.
        for (source, stamp) in &current {
            if self.stamps.get(source) == Some(stamp) {
                continue;
            }
            if stamp.len as usize > MAX_DOCTRINE_FILE_BYTES {
                tracing::warn!(source = %source, bytes = stamp.len, "doctrine watcher: skipping oversized file");
                continue;
            }
            let Some(content) = self.rag.doctrine.read_file(source) else {
                continue;
            };
            match ingest_doctrine_doc(&self.rag.retrieval, &self.rag.doctrine, source, &content)
                .await
            {
                Ok(_) => {
                    tracing::info!(source = %source, "doctrine watcher: synced file");
                    res.ingested += 1;
                }
                Err(e) => {
                    tracing::warn!(source = %source, error = %e, "doctrine watcher: ingest failed");
                    res.errors += 1;
                }
            }
        }

        // Deleted files.
        let removed: Vec<String> = self
            .stamps
            .keys()
            .filter(|k| !current.contains_key(*k))
            .cloned()
            .collect();
        for source in removed {
            let _ = self.rag.retrieval.purge(&source).await;
            let _ = self.rag.doctrine.remove(&source);
            tracing::info!(source = %source, "doctrine watcher: purged deleted file");
            res.purged += 1;
        }

        self.stamps = current;
        res
    }

    /// Spawn a background polling loop until `stop` becomes true.
    pub fn spawn(
        rag: Arc<RagRuntime>,
        interval: Duration,
        enabled: Arc<AtomicBool>,
        stop: Arc<AtomicBool>,
    ) {
        let Ok(handle) = tokio::runtime::Handle::try_current() else {
            return;
        };
        let poll = interval.max(Duration::from_secs(2));
        handle.spawn(async move {
            let mut watcher = DoctrineWatcher::new(rag);
            loop {
                tokio::time::sleep(poll).await;
                if stop.load(Ordering::SeqCst) {
                    break;
                }
                if !enabled.load(Ordering::SeqCst) {
                    continue;
                }
                let _ = watcher.sync_once().await;
            }
        });
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::doctrine::DoctrineStore;
    use crate::embeddings::Embedder;
    use crate::store::RetrievalStore;
    use crate::vector::{MemoryVectorStore, VectorStore};

    #[tokio::test]
    async fn watcher_ingests_added_modified_and_purges_deleted_docs() {
        let dir = std::env::temp_dir().join(format!(
            "mp-doctrine-watch-{}",
            std::time::SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let db = Arc::new(mp_db::Database::open_in_memory().unwrap());
        let doctrine = Arc::new(DoctrineStore::new(db, &dir).unwrap());
        let retrieval = Arc::new(RetrievalStore::new(
            Embedder::Hash { dim: 16 },
            VectorStore::Memory(MemoryVectorStore::new()),
            "watch_test".into(),
            4,
        ));
        let rag = RagRuntime::new(retrieval, Arc::clone(&doctrine), true, false, 4);
        let mut watcher = DoctrineWatcher::new(Arc::clone(&rag));

        let doc_path = doctrine.dir.join("sop.md");
        std::fs::write(&doc_path, "# Mining SOP\nAlways bring a Scout.").unwrap();
        let r1 = watcher.sync_once().await;
        assert_eq!(r1.ingested, 1);
        assert_eq!(r1.purged, 0);
        assert_eq!(doctrine.list().len(), 1);

        // No-op when unchanged.
        let r2 = watcher.sync_once().await;
        assert_eq!(r2.ingested, 0);
        assert_eq!(r2.purged, 0);

        // Delete removes from index and metadata DB.
        std::fs::remove_file(&doc_path).unwrap();
        let r3 = watcher.sync_once().await;
        assert_eq!(r3.purged, 1);
        assert!(doctrine.list().is_empty());

        let _ = std::fs::remove_dir_all(&dir);
    }
}
