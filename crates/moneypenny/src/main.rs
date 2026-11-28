// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Moneypenny bot process (Rust). Replaces `bot/src/index.ts` at cutover.
//! Phase 4: TS live session, local !play/!skip/!queue, Vue HTTP parity,
//! POST /v1/turn (LLM proposes, executor disposes).

mod auto_follow;
mod bot;
mod file_drop;
mod moves;
mod phase0;

use std::net::SocketAddr;
use std::sync::Arc;
use std::time::{Duration, Instant};

use clap::Parser;
use mp_ts::TsSession;
use tracing::{error, info, warn};

#[derive(Parser, Debug)]
#[command(name = "moneypenny", about = "Moneypenny bot (Rust rewrite, WIP)")]
struct Args {
    /// Override data directory (config.json + moneypenny.db).
    #[arg(long, env = "MONEYPENNY_DATA_DIR")]
    data_dir: Option<std::path::PathBuf>,
    /// Open the DB read-only and assert table names, then exit.
    #[arg(long)]
    check_schema: bool,
    /// Do not apply CREATE TABLE (dual-run reader).
    #[arg(long)]
    read_only: bool,
}

#[tokio::main]
async fn main() {
    let _ = dotenvy::dotenv();
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new("info")),
        )
        .json()
        .init();

    let args = Args::parse();
    let mut paths = mp_config::Paths::resolve();
    if let Some(dir) = args.data_dir {
        paths.data_dir = dir.clone();
        paths.config_path = dir.join("config.json");
        paths.db_path = dir.join("moneypenny.db");
    }

    let config = match mp_config::load_config(&paths.config_path) {
        Ok(c) => c,
        Err(e) => {
            error!(error = %e, "config");
            std::process::exit(1);
        }
    };
    info!(
        bind = %config.bind_addr(),
        config = %paths.config_path.display(),
        db = %paths.db_path.display(),
        "starting moneypenny (rust)"
    );

    if args.check_schema || args.read_only {
        if !paths.db_path.exists() {
            error!(path = %paths.db_path.display(), "moneypenny.db not found");
            std::process::exit(2);
        }
        match mp_db::Database::open_read_only(&paths.db_path) {
            Ok(db) => match db.assert_expected_tables() {
                Ok(()) => {
                    let names = db.table_names().unwrap_or_default();
                    info!(tables = names.len(), "schema ok (read-only)");
                    if args.check_schema {
                        return;
                    }
                }
                Err(e) => {
                    error!(error = %e, "schema mismatch");
                    std::process::exit(3);
                }
            },
            Err(e) => {
                error!(error = %e, "open db");
                std::process::exit(2);
            }
        }
    }

    let db = if args.read_only {
        mp_db::Database::open_read_only(&paths.db_path)
    } else {
        mp_db::Database::open(&paths.db_path)
    };
    let db = match db {
        Ok(d) => Arc::new(d),
        Err(e) => {
            error!(error = %e, "sqlite");
            std::process::exit(1);
        }
    };
    if let Err(e) = db.assert_expected_tables() {
        warn!(error = %e, "schema assertion (continuing; Node may still own extra tables)");
    }
    info!(
        users = db.user_count().unwrap_or(0),
        opus = mp_audio::native_audio_backend(),
        "database ready"
    );

    let config = Arc::new(config);
    let music_dir = std::env::var("MUSIC_DIR")
        .ok()
        .filter(|s| !s.is_empty())
        .map(std::path::PathBuf::from)
        .unwrap_or_else(|| std::env::current_dir().unwrap_or_default().join("music"));
    let protected = config.playback_ban_protected_artists.clone();
    let blacklist = Arc::new(mp_music::PlaybackBlacklist::new(
        Arc::clone(&db),
        move || protected.clone(),
    ));
    let station = Arc::new(mp_music::MusicStation::new(&music_dir, Some(blacklist)));
    station
        .player
        .set_bitrate_kbps(config.music_opus_bitrate_kbps as i32);
    station.set_youtube_save_enabled(config.youtube_save_enabled);
    station.attach_yt_library(Arc::new(mp_music::YtLibrary::new(
        Arc::clone(&db),
        &music_dir,
        station.youtube.clone(),
    )));
    info!(dir = %music_dir.display(), tracks = station.local.track_count(), "music library");

    let rights = if !config.rights_enabled {
        None
    } else if let Some(v) = &config.rights {
        match mp_rights::parse_rights_config(v) {
            Some(c) => Some(Arc::new(mp_rights::RightsEngine::new(c))),
            None => {
                warn!("rights JSON invalid — using admin_groups fallback (fail closed)");
                Some(Arc::new(mp_rights::RightsEngine::new(
                    mp_control::legacy_rights_config(&config.admin_groups),
                )))
            }
        }
    } else {
        Some(Arc::new(mp_rights::RightsEngine::new(
            mp_control::legacy_rights_config(&config.admin_groups),
        )))
    };

    let addr: SocketAddr = match config.bind_addr().parse() {
        Ok(a) => a,
        Err(_) => {
            error!(addr = %config.bind_addr(), "invalid bind address");
            std::process::exit(1);
        }
    };

    let mut executor =
        mp_control::CommandExecutor::new(Arc::clone(&station), config.command_prefix.clone());
    executor.protected_artists = config.playback_ban_protected_artists.clone();
    let executor = Arc::new(executor);

    let embed_url = if config.embedding_url.trim().is_empty() {
        std::env::var("EMBEDDING_URL").unwrap_or_default()
    } else {
        config.embedding_url.clone()
    };
    let vector_url = if config.vector_db_url.trim().is_empty() {
        std::env::var("VECTOR_DB_URL").unwrap_or_default()
    } else {
        config.vector_db_url.clone()
    };
    let retrieval = Arc::new(mp_rag::RetrievalStore::new(
        mp_rag::build_embedder(&embed_url, &config.embedding_model),
        mp_rag::build_vector_store(&vector_url),
        if config.rag_collection.is_empty() {
            "moneypenny_docs".into()
        } else {
            config.rag_collection.clone()
        },
        config.rag_top_k as usize,
    ));
    let doctrine = Arc::new(
        mp_rag::DoctrineStore::new(Arc::clone(&db), &paths.data_dir).unwrap_or_else(|e| {
            error!(error = %e, "doctrine store");
            std::process::exit(1);
        }),
    );
    let rag = mp_rag::RagRuntime::new(
        retrieval,
        doctrine,
        config.rag_enabled,
        config.memory_enabled,
        config.rag_top_k as usize,
    );
    rag.set_mempalace_enabled(config.mempalace_enabled);
    rag.set_kg_enabled(config.kg_enabled);
    rag.set_claim_check_enabled(config.claim_check_enabled);
    rag.set_playbooks_enabled(config.playbooks_enabled);
    if !config.reranker_url.trim().is_empty() {
        rag.retrieval.set_reranker(Some(mp_rag::RerankerClient::new(
            &config.reranker_url,
            &config.reranker_model,
            30_000,
        )));
    }
    info!(
        rag = config.rag_enabled,
        memory = config.memory_enabled,
        reranker = rag.retrieval.reranker_enabled(),
        claim_check = config.claim_check_enabled,
        playbooks = config.playbooks_enabled,
        doctrine_watch = config.doctrine_watch_enabled,
        embed = %if embed_url.is_empty() { "hash-dev" } else { embed_url.as_str() },
        vectors = %if vector_url.is_empty() { "memory" } else { vector_url.as_str() },
        "rag runtime"
    );

    let state = mp_http::AppState::new(
        Arc::clone(&db),
        Arc::clone(&config),
        paths.static_dir.clone(),
    )
    .with_music(Arc::clone(&station), Arc::clone(&executor), rights.clone())
    .with_rag(Arc::clone(&rag))
    .with_mcp(mp_mcp::McpConfig::from_env())
    .with_config_path(paths.config_path.clone());
    let voice = Arc::clone(&state.voice);
    let radio = Arc::clone(&state.radio);
    let roast = Arc::clone(&state.roast);
    let speech = state.speech.clone();
    {
        let rag_c = Arc::clone(&rag);
        let db_c = Arc::clone(&db);
        let retrieve: mp_brain::RetrieveFn = Arc::new(move |q, ctx| {
            let rag = Arc::clone(&rag_c);
            let db = Arc::clone(&db_c);
            Box::pin(async move {
                let mut sources = Vec::new();
                if rag.rag_enabled() {
                    let allowed = ctx.allowed_classifications.clone();
                    let chunks = rag
                        .retrieval
                        .query(&q, Some(rag.top_k()), allowed.as_deref())
                        .await;
                    for c in chunks {
                        sources.push(mp_brain::TurnSource {
                            source: c.source,
                            text: Some(c.text),
                            classification: Some(c.classification),
                            score: Some(c.score),
                        });
                    }
                }
                if rag.playbooks_enabled()
                    && let Some(hints) = rag.playbooks.format_hints(&q, 3)
                {
                    sources.push(mp_brain::TurnSource {
                        source: "playbooks".into(),
                        text: Some(hints),
                        classification: Some("unclassified".into()),
                        score: Some(0.8),
                    });
                }
                if rag.kg_enabled() {
                    for (text, source) in rag.kg.recall_for_question(&q).await {
                        sources.push(mp_brain::TurnSource {
                            source,
                            text: Some(text),
                            classification: Some("unclassified".into()),
                            score: Some(0.85),
                        });
                    }
                }
                if rag.memory_enabled()
                    && let Some(uid) = ctx.user_uid.as_deref() {
                        if let Ok(facts) = db.memory().recall(uid, 25) {
                            for f in facts {
                                sources.push(mp_brain::TurnSource {
                                    source: "your memory".into(),
                                    text: Some(f.fact),
                                    classification: Some("unclassified".into()),
                                    score: Some(1.0),
                                });
                            }
                        }
                        if rag.mempalace_enabled()
                            && let Some(c) = rag.mempalace.clone() {
                                for fact in c.search(uid, &q, 15).await {
                                    sources.push(mp_brain::TurnSource {
                                        source: "your memory".into(),
                                        text: Some(fact),
                                        classification: Some("unclassified".into()),
                                        score: Some(0.9),
                                    });
                                }
                            }
                    }
                Ok(sources)
            })
        });
        state.brain.set_retrieve(retrieve).await;

        let rag_cc = Arc::clone(&rag);
        let brain_cc = Arc::clone(&state.brain);
        let post_check: mp_brain::PostCheckFn = Arc::new(move |question, draft, sources| {
            let rag = Arc::clone(&rag_cc);
            let brain = Arc::clone(&brain_cc);
            Box::pin(async move {
                if !rag.claim_check_enabled() {
                    return None;
                }
                let src_texts: Vec<&str> = sources
                    .iter()
                    .filter_map(|s| s.text.as_deref())
                    .filter(|t| !t.trim().is_empty())
                    .collect();
                if src_texts.is_empty() {
                    return None;
                }
                let report = mp_rag::check_claims(
                    &draft,
                    &src_texts,
                    mp_rag::DEFAULT_SUPPORT_THRESHOLD,
                );
                if report.unsupported.is_empty() {
                    return None;
                }
                let context = src_texts.join("\n---\n");
                let prompt = mp_rag::build_revision_prompt(
                    &question,
                    &draft,
                    &report.unsupported,
                    &context,
                );
                brain
                    .complete_plain(
                        "You verify factual grounding against org doctrine. Revise concisely.",
                        &prompt,
                    )
                    .await
            })
        });
        state.brain.set_post_check(post_check).await;
    }
    let brain = Arc::clone(&state.brain);
    let sc_org = Arc::clone(&state.sc_org);
    let follow = Arc::clone(&state.follow);
    start_watchdog();

    // HANDSET_BIND is the pocket listener (for example 192.168.1.250:3001).
    // Unset, blank, unparseable, 0.0.0.0, ::, or the admin address skips it.
    // HANDSET_ADVERTISE is the host:port a pair code prints. Mint reads it
    // only while the handset socket is up. Redeem does not.
    // A binary upgrade with neither variable set does not open a port.
    let handset_bind = std::env::var("HANDSET_BIND")
        .ok()
        .as_deref()
        .and_then(|raw| mp_http::parse_handset_bind(raw, addr));
    let shutdown = mp_http::CancellationToken::new();
    let http_stop = shutdown.clone();
    let ts_stop = shutdown.clone();
    let watch_stop = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let watch_enabled = Arc::new(std::sync::atomic::AtomicBool::new(
        config.doctrine_watch_enabled,
    ));
    if config.doctrine_watch_enabled {
        mp_rag::DoctrineWatcher::spawn(
            Arc::clone(&rag),
            Duration::from_secs(5),
            Arc::clone(&watch_enabled),
            Arc::clone(&watch_stop),
        );
    }
    let watch_stop_sig = Arc::clone(&watch_stop);
    tokio::spawn(async move {
        mp_http::wait_for_shutdown_signal().await;
        watch_stop_sig.store(true, std::sync::atomic::Ordering::SeqCst);
        shutdown.cancel();
        // TeamSpeak disconnect can block a worker past the point where
        // `timeout` can fire, and the user manager's stop budget is 10s.
        // Exit before systemd SIGKILLs. A clean return from main ends the
        // process first and does not wait for this thread.
        let _ = std::thread::Builder::new()
            .name("mp-shutdown".into())
            .spawn(|| {
                std::thread::sleep(Duration::from_secs(7));
                warn!("shutdown budget elapsed; exiting");
                std::process::exit(0);
            });
    });
    let mut http = tokio::spawn(async move {
        if let Err(e) = mp_http::serve_until(state, addr, handset_bind, http_stop).await {
            error!(error = %e, "http server");
        }
    });

    start_teamspeak(
        Arc::clone(&station),
        rights,
        config.command_prefix.clone(),
        config.command_aliases.clone(),
        &paths.data_dir,
        bot::BotServices {
            db: Arc::clone(&db),
            brain,
            rag: Some(rag),
            sc_org,
        },
        voice,
        radio,
        roast,
        speech,
        follow,
        config.playback_ban_protected_artists.clone(),
        Arc::clone(&config),
        ts_stop,
    )
    .await;

    // Dropping the JoinHandle detaches the server. Abort it if graceful
    // shutdown is still holding a connection when the stop budget ends.
    tokio::select! {
        joined = &mut http => {
            if let Err(e) = joined {
                warn!(error = %e, "http task");
            }
        }
        _ = tokio::time::sleep(Duration::from_secs(3)) => {
            http.abort();
            warn!("http shutdown still running; aborting");
        }
    }
}

#[allow(clippy::too_many_arguments)]
async fn start_teamspeak(
    station: Arc<mp_music::MusicStation>,
    rights: Option<Arc<mp_rights::RightsEngine>>,
    prefix: String,
    aliases: std::collections::HashMap<String, String>,
    data_dir: &std::path::Path,
    services: bot::BotServices,
    voice: Arc<mp_voice::VoiceRuntime>,
    radio: Arc<mp_radio::RadioRuntime>,
    roast: Arc<mp_http::RoastRuntime>,
    speech: Option<Arc<mp_music::ChannelSpeech>>,
    follow: Arc<mp_http::FollowRuntime>,
    protected_artists: Vec<String>,
    bot_config: Arc<mp_config::BotConfig>,
    shutdown: mp_http::CancellationToken,
) {
    #[cfg(feature = "ts6")]
    {
        if let Some(cfg) = mp_ts::TsConnectConfig::from_env(data_dir) {
            let session = Arc::new(mp_ts::LiveSession::new(cfg));
            let (sched, mut driver) = mp_ts::ReconnectScheduler::pair(2_000, 60_000);
            {
                let s = Arc::clone(&session);
                let sched = sched.clone();
                let st = Arc::clone(&station);
                tokio::spawn(async move {
                    let mut rx = s.subscribe();
                    loop {
                        match rx.recv().await {
                            Ok(mp_ts::TsEvent::Disconnected { .. }) if !s.is_closing() => {
                                st.set_connected(false);
                                sched.schedule("bot", "disconnected");
                            }
                            Ok(mp_ts::TsEvent::Connected) => {
                                st.set_connected(true);
                                sched.reset("bot");
                            }
                            Err(tokio::sync::broadcast::error::RecvError::Closed) => break,
                            _ => {}
                        }
                    }
                });
            }
            let moves = Arc::new(moves::MoveRuntime::new(session.query().cloned()));
            let speech =
                speech.unwrap_or_else(|| mp_music::ChannelSpeech::new(Arc::clone(&station)));
            let mut phase_ex =
                mp_control::CommandExecutor::new(Arc::clone(&station), prefix.clone());
            phase_ex.protected_artists = protected_artists;
            let phase_ex = Arc::new(phase_ex);
            let query = session.query().cloned().filter(|_| {
                std::env::var("TS6_API_KEY")
                    .ok()
                    .is_some_and(|s| !s.trim().is_empty())
            });
            let session_roles = Arc::new(mp_http::SessionHandle::from_bot_config(
                bot_config.as_ref(),
                query.map(|client| {
                    Arc::new(HttpQuerySession { client }) as Arc<dyn mp_http::SessionQuery>
                }),
            ));
            file_drop::spawn_file_drop_poller(
                Arc::clone(&session),
                Arc::clone(&services.db),
                Arc::clone(&station),
                services.rag.clone(),
                Arc::new(std::sync::RwLock::new(bot_config.as_ref().clone())),
                shutdown.clone(),
            );
            // Shutdown still needs the radio handle after the loop takes its own.
            let radio_stop = Arc::clone(&radio);
            let loop_ = bot::BotLoop::new(
                Arc::clone(&session),
                Arc::clone(&station),
                rights,
                prefix,
                aliases,
                services,
                voice,
                radio,
                roast,
                moves,
                speech,
                crate::auto_follow::AutoFollow::new(follow),
                phase_ex.as_ref().clone(),
                session_roles,
            );
            let session_c = Arc::clone(&session);
            let station_c = Arc::clone(&station);
            let session_r = Arc::clone(&session);
            let station_r = Arc::clone(&station);
            let phase_r = Arc::clone(&phase_ex);
            tokio::select! {
                _ = async {
                    match session_c.connect().await {
                        Ok(()) => {
                            info!("ts session: live (tsclient-rs)");
                            station_c.set_connected(true);
                            crate::phase0::spawn_after_first_connect(Arc::clone(&phase_ex));
                        }
                        Err(e) => {
                            error!(error = %e, "ts connect failed — HTTP still up, will reconnect");
                            station_c.set_connected(false);
                            sched.schedule("bot", "initial-connect");
                        }
                    }
                    std::future::pending::<()>().await;
                } => {}
                _ = loop_.run() => {}
                _ = driver.run(move |_id| {
                    let s = Arc::clone(&session_r);
                    let st = Arc::clone(&station_r);
                    let ex = Arc::clone(&phase_r);
                    async move {
                        match s.reconnect().await {
                            Ok(()) => {
                                st.set_connected(true);
                                crate::phase0::spawn_after_first_connect(ex);
                                Ok(())
                            }
                            Err(e) => Err(e.to_string()),
                        }
                    }
                }) => {}
                _ = shutdown.cancelled() => {}
            }
            info!("shutdown: stopping playback");
            let mut cfg = radio_stop.config();
            cfg.enabled = false;
            radio_stop.apply(cfg);
            station.player.stop();
            station.queue.lock().expect("queue").clear();
            // Cap the wait. disconnect() may ignore cancellation once it is
            // inside the client; the 7s process exit is the backstop.
            let _ = tokio::time::timeout(Duration::from_secs(3), session.close()).await;
            info!("shutdown: playback stopped, teamspeak closed");
            return;
        }
        let _ = (voice, radio, roast, speech, follow);
        info!("TS6_HOST empty — HTTP only (no TeamSpeak)");
        shutdown.cancelled().await;
    }
    #[cfg(not(feature = "ts6"))]
    {
        let _ = (
            station, rights, prefix, aliases, data_dir, services, voice, radio, roast, speech,
            follow, bot_config,
        );
        info!("ts session: mock (built without ts6 feature)");
        shutdown.cancelled().await;
    }
}

#[cfg(feature = "ts6")]
struct HttpQuerySession {
    client: mp_ts::QueryClient,
}

#[cfg(feature = "ts6")]
impl mp_http::SessionQuery for HttpQuerySession {
    fn list_members<'a>(
        &'a self,
        sgid: i64,
    ) -> std::pin::Pin<Box<dyn std::future::Future<Output = Result<Vec<i64>, String>> + Send + 'a>>
    {
        Box::pin(async move { self.client.server_group_client_ids(sgid).await })
    }

    fn remove_member<'a>(
        &'a self,
        sgid: i64,
        cldbid: i64,
    ) -> std::pin::Pin<Box<dyn std::future::Future<Output = Result<(), String>> + Send + 'a>> {
        Box::pin(async move { self.client.server_group_del_client(sgid, cldbid).await })
    }
}

fn start_watchdog() {
    let limit_mb: u64 = std::env::var("WATCHDOG_MEMORY_MB")
        .ok()
        .and_then(|s| s.parse().ok())
        .unwrap_or(0);
    tokio::spawn(async move {
        let mut interval = tokio::time::interval(Duration::from_secs(30));
        let started = Instant::now();
        loop {
            interval.tick().await;
            if limit_mb > 0 {
                // RSS via /proc; 0 on non-linux.
                if let Some(rss) = rss_mb()
                    && rss > limit_mb {
                        error!(rss_mb = rss, limit_mb, "memory ceiling exceeded");
                        std::process::exit(2);
                    }
            }
            tracing::debug!(uptime_s = started.elapsed().as_secs(), "watchdog tick");
        }
    });
}

fn rss_mb() -> Option<u64> {
    if let Ok(status) = std::fs::read_to_string("/proc/self/status") {
        for line in status.lines() {
            if let Some(rest) = line.strip_prefix("VmRSS:")
                && let Some(kb_str) = rest.split_whitespace().next()
                && let Ok(kb) = kb_str.parse::<u64>()
            {
                return Some(kb / 1024);
            }
        }
    }
    let stat = std::fs::read_to_string("/proc/self/statm").ok()?;
    let pages: u64 = stat.split_whitespace().nth(1)?.parse().ok()?;
    let page = 4096u64;
    Some(pages * page / (1024 * 1024))
}
