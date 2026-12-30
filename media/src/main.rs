// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! `moneypenny-media` binary entrypoint.
//!
//! Owns TeamSpeak 6 connectivity (UDP voice + chat + HTTP WebQuery), per-speaker
//! Opus decoding, real 2-bus 48 kHz stereo PCM mixing, ffmpeg playback, and the
//! local Unix Domain Socket IPC bridge to `moneypenny-app`.

use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::time::{Duration, Instant};

use clap::Parser;
use tokio::net::{UnixListener, UnixStream};
use tokio::sync::mpsc;

use moneypenny_media::audio::mixer::MixerConfig;
#[cfg(feature = "opus")]
use moneypenny_media::audio::{codec::NativeOpus, rx_pool::SpeakerDecoderPool};
use moneypenny_media::audio::{
    CHANNELS, FRAME_DURATION_MS, PCM_FRAME_BYTES, SAMPLE_RATE, native_opus_available,
};
use moneypenny_media::fallback::try_handle_fallback;
use moneypenny_media::ipc::{
    BanInfo, ChannelInfo, ClientInfo, IpcCommand, IpcEvent, IpcFrame, ServerGroupInfo, read_frame,
    write_frame,
};
use moneypenny_media::player::ffmpeg::clamp_music_opus_bitrate_kbps;
use moneypenny_media::player::{MediaEngine, PlayerEvent};
use moneypenny_media::ts::{
    CODEC_OPUS_MUSIC, LiveSession, OpusPacket, Target, TsConnectConfig, TsEvent, TsSession,
    TsSessionExt, WhisperSpec, reconnect_delay_ms,
};

#[derive(Parser, Debug)]
#[command(name = "moneypenny-media", version)]
struct Args {
    /// Unix Domain Socket path for moneypenny-app IPC.
    #[arg(long, env = "MEDIA_SOCKET_PATH")]
    socket: Option<PathBuf>,

    /// Data directory (stores generated ts-identity.txt if TS_IDENTITY env is unset).
    #[arg(long, env = "DATA_DIR", default_value = "./data")]
    data_dir: PathBuf,

    /// Music directory root allowed for local file playback.
    #[arg(long, env = "MUSIC_DIR", default_value = "./music")]
    music_dir: PathBuf,

    /// Target Opus music bitrate in kbps (0 = libopus Auto, 24..=160).
    #[arg(long, env = "MUSIC_OPUS_BITRATE_KBPS", default_value_t = 64)]
    bitrate_kbps: i32,
}

fn default_socket_path_from(xdg_runtime_dir: Option<PathBuf>) -> PathBuf {
    let base = xdg_runtime_dir
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or_else(std::env::temp_dir);
    base.join("moneypenny").join("media.sock")
}

#[tokio::main]
async fn main() {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "moneypenny_media=info".into()),
        )
        .init();

    let args = Args::parse();
    let socket_path = args.socket.unwrap_or_else(|| {
        default_socket_path_from(std::env::var_os("XDG_RUNTIME_DIR").map(PathBuf::from))
    });
    tracing::info!(
        socket = %socket_path.display(),
        music_dir = %args.music_dir.display(),
        native_opus = native_opus_available(),
        "starting moneypenny-media"
    );

    let allowed_roots = vec![args.music_dir.clone(), args.data_dir.clone()];
    let (engine, mut player_events) = MediaEngine::new(allowed_roots, MixerConfig::default());

    let session: Option<Arc<LiveSession>> =
        TsConnectConfig::from_env(&args.data_dir).map(|cfg| Arc::new(LiveSession::new(cfg)));

    let shutdown = Arc::new(AtomicBool::new(false));
    let app_connected = Arc::new(AtomicBool::new(false));
    let tee_enabled = Arc::new(AtomicBool::new(false));
    let rx_voice_rate = Arc::new(AtomicU32::new(16_000));
    let (ctrl_tx, ctrl_rx) = mpsc::channel::<IpcFrame>(512);
    let (voice_tx, voice_rx) = mpsc::channel::<IpcFrame>(256);
    let ctrl_rx = Arc::new(tokio::sync::Mutex::new(ctrl_rx));
    let voice_rx = Arc::new(tokio::sync::Mutex::new(voice_rx));

    // Spawn 20 ms paced master mixer -> Opus encoder -> TS6 UDP voice thread.
    let mixer_engine = Arc::clone(&engine);
    let mixer_session = session.clone();
    let mixer_shutdown = Arc::clone(&shutdown);
    let bitrate_kbps = clamp_music_opus_bitrate_kbps(args.bitrate_kbps);
    std::thread::Builder::new()
        .name("audio-clock".into())
        .spawn(move || {
            run_audio_clock(mixer_engine, mixer_session, mixer_shutdown, bitrate_kbps);
        })
        .expect("spawn audio-clock");

    // Optional live 48 kHz stereo PCM monitor tee over IPC (`0x05`) for browser audio monitor.
    {
        let tee_engine = Arc::clone(&engine);
        let tee_voice_tx = voice_tx.clone();
        let tee_flag = Arc::clone(&tee_enabled);
        let tee_app = Arc::clone(&app_connected);
        tokio::spawn(async move {
            let mut rx = tee_engine.subscribe_pcm_tee();
            let silence = vec![0u8; PCM_FRAME_BYTES];
            loop {
                if !tee_app.load(Ordering::Relaxed) || !tee_flag.load(Ordering::Relaxed) {
                    while rx.try_recv().is_ok() {}
                    tokio::time::sleep(Duration::from_millis(50)).await;
                    continue;
                }
                match tokio::time::timeout(Duration::from_millis(25), rx.recv()).await {
                    Ok(Ok(pcm_48k)) => {
                        let _ = tee_voice_tx.try_send(IpcFrame::MixPcm { pcm_48k });
                    }
                    Ok(Err(tokio::sync::broadcast::error::RecvError::Lagged(_))) => continue,
                    Ok(Err(tokio::sync::broadcast::error::RecvError::Closed)) => break,
                    Err(_) => {
                        let _ = tee_voice_tx.try_send(IpcFrame::MixPcm {
                            pcm_48k: silence.clone(),
                        });
                    }
                }
            }
        });
    }

    // Forward PlayerEvents -> priority IPC control queue (when app is connected).
    let player_ctrl_tx = ctrl_tx.clone();
    let player_app_connected = Arc::clone(&app_connected);
    tokio::spawn(async move {
        while let Some(ev) = player_events.recv().await {
            if !player_app_connected.load(Ordering::Relaxed) {
                continue;
            }
            let ipc_ev = match ev {
                PlayerEvent::TrackStarted { track_id, source } => {
                    IpcEvent::PlayerTrackStarted { track_id, source }
                }
                PlayerEvent::TrackEnded { track_id, reason } => {
                    IpcEvent::PlayerTrackEnded { track_id, reason }
                }
                PlayerEvent::TrackError { track_id, error } => {
                    IpcEvent::PlayerTrackError { track_id, error }
                }
            };
            send_event(&player_ctrl_tx, &ipc_ev);
        }
    });

    // Spawn TeamSpeak supervisor + event/voice pump if TS6_HOST is configured.
    if let Some(ts) = session.clone() {
        let ts_conn = Arc::clone(&ts);
        let ts_shutdown = Arc::clone(&shutdown);
        std::thread::Builder::new()
            .name("ts-supervisor".into())
            .spawn(move || {
                let rt = tokio::runtime::Builder::new_current_thread()
                    .enable_all()
                    .build()
                    .expect("ts-supervisor runtime");
                rt.block_on(async move {
                    let mut attempt: u32 = 0;
                    while !ts_shutdown.load(Ordering::SeqCst) {
                        match ts_conn.connect().await {
                            Ok(()) => {
                                attempt = 0;
                                tracing::info!("ts session: live");
                                while ts_conn.is_connected() && !ts_shutdown.load(Ordering::SeqCst)
                                {
                                    tokio::time::sleep(Duration::from_millis(500)).await;
                                }
                            }
                            Err(e) => {
                                tracing::warn!(error = %e, "ts connect failed");
                            }
                        }
                        if ts_shutdown.load(Ordering::SeqCst) {
                            break;
                        }
                        let delay = reconnect_delay_ms(attempt, 2_000, 60_000);
                        attempt = attempt.saturating_add(1);
                        tracing::info!(delay_ms = delay, "scheduling ts reconnect");
                        tokio::time::sleep(Duration::from_millis(delay)).await;
                    }
                });
            })
            .expect("spawn ts-supervisor");

        let ts_ev_session = Arc::clone(&ts);
        let ts_ev_engine = Arc::clone(&engine);
        let ts_ctrl_tx = ctrl_tx.clone();
        let ts_voice_tx = voice_tx.clone();
        let ts_app_connected = Arc::clone(&app_connected);
        let ts_rx_rate = Arc::clone(&rx_voice_rate);
        tokio::spawn(async move {
            run_ts_event_pump(
                ts_ev_session,
                ts_ev_engine,
                ts_ctrl_tx,
                ts_voice_tx,
                ts_app_connected,
                ts_rx_rate,
            )
            .await;
        });
    } else {
        tracing::info!("TS6_HOST unset — running in media/IPC-only mode");
    }

    // Bind Unix Domain Socket with 0600 permissions.
    if let Some(parent) = socket_path.parent()
        && !parent.as_os_str().is_empty()
    {
        std::fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(parent)
            .expect("create UDS socket parent directory");
        if parent != Path::new("/") && parent != Path::new("/tmp") && parent != std::env::temp_dir()
        {
            std::fs::set_permissions(parent, std::fs::Permissions::from_mode(0o700))
                .expect("chmod 0700 on UDS socket parent directory");
        }
    }
    let _ = std::fs::remove_file(&socket_path);
    let listener = UnixListener::bind(&socket_path).expect("bind UDS IPC socket");
    std::fs::set_permissions(&socket_path, std::fs::Permissions::from_mode(0o600))
        .expect("chmod 0600 on UDS IPC socket");
    tracing::info!(socket = %socket_path.display(), "IPC socket listening");

    let accept_engine = Arc::clone(&engine);
    let accept_session = session.clone();
    let accept_connected = Arc::clone(&app_connected);
    let accept_tee = Arc::clone(&tee_enabled);
    let accept_ctrl_tx = ctrl_tx.clone();
    let accept_ctrl_rx = Arc::clone(&ctrl_rx);
    let accept_voice_rx = Arc::clone(&voice_rx);
    let accept_rx_rate = Arc::clone(&rx_voice_rate);

    tokio::select! {
        _ = async {
            loop {
                match listener.accept().await {
                    Ok((stream, _addr)) => {
                        tracing::info!("moneypenny-app connected over IPC");
                        accept_tee.store(false, Ordering::SeqCst);
                        accept_connected.store(true, Ordering::SeqCst);
                        handle_ipc_client(
                            stream,
                            Arc::clone(&accept_engine),
                            accept_session.clone(),
                            Arc::clone(&accept_tee),
                            accept_ctrl_tx.clone(),
                            Arc::clone(&accept_ctrl_rx),
                            Arc::clone(&accept_voice_rx),
                            Arc::clone(&accept_rx_rate),
                        ).await;
                        accept_tee.store(false, Ordering::SeqCst);
                        accept_connected.store(false, Ordering::SeqCst);
                        tracing::warn!("moneypenny-app disconnected — emergency fallback active");
                    }
                    Err(e) => {
                        tracing::error!(error = %e, "UDS accept error");
                        tokio::time::sleep(Duration::from_millis(100)).await;
                    }
                }
            }
        } => {}
        _ = shutdown_signal() => {
            tracing::info!("shutdown signal received");
        }
    }

    shutdown.store(true, Ordering::SeqCst);
    engine.stop();
    engine.flush_voice();
    let _ = engine.set_icecast(None);
    if let Some(ts) = session {
        ts.close().await;
    }
    let _ = std::fs::remove_file(&socket_path);
}

async fn shutdown_signal() {
    let ctrl_c = async {
        let _ = tokio::signal::ctrl_c().await;
    };
    #[cfg(unix)]
    let terminate = async {
        if let Ok(mut sig) =
            tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
        {
            sig.recv().await;
        }
    };
    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();
    tokio::select! {
        _ = ctrl_c => {}
        _ = terminate => {}
    }
}

fn run_audio_clock(
    engine: Arc<MediaEngine>,
    session: Option<Arc<LiveSession>>,
    shutdown: Arc<AtomicBool>,
    bitrate_kbps: u32,
) {
    #[cfg(feature = "opus")]
    let mut encoder = {
        let mut enc = NativeOpus::new(SAMPLE_RATE, CHANNELS).expect("init opus encoder");
        let _ = enc.set_bitrate_bps((bitrate_kbps as i32) * 1000);
        enc
    };
    #[cfg(not(feature = "opus"))]
    let _ = (bitrate_kbps, SAMPLE_RATE, CHANNELS);

    let mixer = engine.mixer();
    let frame_period = Duration::from_millis(FRAME_DURATION_MS);
    let mut next_tick = Instant::now();

    while !shutdown.load(Ordering::Relaxed) {
        let frame_opt = {
            let mut m = mixer.lock().expect("mixer lock");
            m.next_frame()
        };

        if let Some(pcm_frame) = frame_opt {
            engine.publish_tee_frame(&pcm_frame);
            #[cfg(feature = "opus")]
            if let Some(ts) = session.as_ref()
                && ts.is_connected()
                && let Ok(encoded) = encoder.encode(&pcm_frame)
            {
                let _ = ts.send_opus_now(OpusPacket {
                    codec: CODEC_OPUS_MUSIC,
                    data: encoded,
                });
            }
            #[cfg(not(feature = "opus"))]
            let _ = (
                &session,
                CODEC_OPUS_MUSIC,
                OpusPacket {
                    codec: 0,
                    data: vec![],
                },
            );
        }

        next_tick += frame_period;
        let now = Instant::now();
        if next_tick > now {
            std::thread::sleep(next_tick - now);
        } else if now.duration_since(next_tick) > Duration::from_millis(200) {
            next_tick = now;
        }
    }
}

async fn run_ts_event_pump(
    session: Arc<LiveSession>,
    engine: Arc<MediaEngine>,
    ctrl_tx: mpsc::Sender<IpcFrame>,
    voice_tx: mpsc::Sender<IpcFrame>,
    app_connected: Arc<AtomicBool>,
    rx_voice_rate: Arc<AtomicU32>,
) {
    let mut rx = session.subscribe();
    #[cfg(feature = "opus")]
    let mut decoder_pool = SpeakerDecoderPool::new();

    while let Ok(ev) = rx.recv().await {
        match ev {
            TsEvent::Connected => {
                if app_connected.load(Ordering::Relaxed) {
                    send_event(
                        &ctrl_tx,
                        &IpcEvent::TsConnected {
                            ts_client_id: session.client_id(),
                            ts_channel_id: session.channel_id(),
                        },
                    );
                }
            }
            TsEvent::Disconnected { reason } => {
                if app_connected.load(Ordering::Relaxed) {
                    send_event(&ctrl_tx, &IpcEvent::TsDisconnected { reason });
                }
            }
            TsEvent::TextMessage {
                invoker_id,
                invoker_uid,
                invoker_name,
                body,
                invoker_groups,
            } => {
                if invoker_id == session.client_id() {
                    continue;
                }
                if !app_connected.load(Ordering::SeqCst) {
                    if let Some(reply) = try_handle_fallback(&body, &engine) {
                        let _ = session.send_text(Target::Channel, &reply).await;
                    }
                    continue;
                }
                let groups = session.groups_for(invoker_id, invoker_groups).await;
                send_event(
                    &ctrl_tx,
                    &IpcEvent::TsChat {
                        invoker_id,
                        invoker_uid,
                        invoker_name,
                        invoker_groups: groups,
                        body,
                    },
                );
            }
            TsEvent::Poke {
                invoker_id,
                invoker_uid,
                invoker_name,
                body,
            } => {
                if !app_connected.load(Ordering::Relaxed) {
                    continue;
                }
                let groups = session.groups_for(invoker_id, Vec::new()).await;
                send_event(
                    &ctrl_tx,
                    &IpcEvent::TsPoke {
                        invoker_id,
                        invoker_uid,
                        invoker_name,
                        invoker_groups: groups,
                        body,
                    },
                );
            }
            TsEvent::ClientEnter {
                client_id,
                nickname,
                channel_id,
            } => {
                if app_connected.load(Ordering::Relaxed) {
                    send_event(
                        &ctrl_tx,
                        &IpcEvent::TsClientEnter {
                            client_id,
                            nickname,
                            channel_id,
                        },
                    );
                }
            }
            TsEvent::ClientLeave { client_id } => {
                #[cfg(feature = "opus")]
                decoder_pool.remove_speaker(client_id);
                if app_connected.load(Ordering::Relaxed) {
                    send_event(&ctrl_tx, &IpcEvent::TsClientLeave { client_id });
                }
            }
            TsEvent::ClientMoved {
                client_id,
                target_channel_id,
            } => {
                if app_connected.load(Ordering::Relaxed) {
                    send_event(
                        &ctrl_tx,
                        &IpcEvent::TsClientMoved {
                            client_id,
                            target_channel_id,
                        },
                    );
                }
            }
            TsEvent::VoiceData {
                client_id,
                codec,
                opus,
            } => {
                #[cfg(feature = "opus")]
                if app_connected.load(Ordering::Relaxed) {
                    let rate = rx_voice_rate.load(Ordering::Relaxed);
                    if let Ok(Some(decoded)) =
                        decoder_pool.decode_packet(client_id, codec, &opus, rate)
                    {
                        let _ = voice_tx.try_send(IpcFrame::RxVoicePcm {
                            speaker_id: decoded.speaker_id,
                            dtx: decoded.dtx,
                            sample_rate: rate,
                            is_whisper: false, // tsclient-rs VoiceData has no whisper bit
                            pcm_16k: decoded.pcm_16k,
                        });
                    }
                }
                #[cfg(not(feature = "opus"))]
                let _ = (client_id, codec, opus, &voice_tx);
            }
        }
    }
}

fn send_event(tx: &mpsc::Sender<IpcFrame>, ev: &IpcEvent) {
    if let Ok(json) = serde_json::to_string(ev) {
        let _ = tx.try_send(IpcFrame::ControlJson(json));
    }
}

#[allow(clippy::too_many_arguments)]
async fn handle_ipc_client(
    stream: UnixStream,
    engine: Arc<MediaEngine>,
    session: Option<Arc<LiveSession>>,
    tee_enabled: Arc<AtomicBool>,
    ctrl_tx: mpsc::Sender<IpcFrame>,
    ctrl_rx: Arc<tokio::sync::Mutex<mpsc::Receiver<IpcFrame>>>,
    voice_rx: Arc<tokio::sync::Mutex<mpsc::Receiver<IpcFrame>>>,
    rx_voice_rate: Arc<AtomicU32>,
) {
    let (mut reader, mut writer) = stream.into_split();

    // Drain any stale frames left over before this client handshake.
    {
        let mut crx = ctrl_rx.lock().await;
        while crx.try_recv().is_ok() {}
        let mut vrx = voice_rx.lock().await;
        while vrx.try_recv().is_ok() {}
    }

    let hello = IpcEvent::Hello {
        version: env!("CARGO_PKG_VERSION").to_string(),
        native_opus: native_opus_available(),
        ts_connected: session.as_ref().is_some_and(|s| s.is_connected()),
        ts_client_id: session.as_ref().map_or(0, |s| s.client_id()),
        ts_channel_id: session.as_ref().map_or(0, |s| s.channel_id()),
    };
    if let Ok(json) = serde_json::to_string(&hello)
        && write_frame(&mut writer, &IpcFrame::ControlJson(json))
            .await
            .is_err()
    {
        return;
    }

    let write_task = tokio::spawn(async move {
        let mut crx = ctrl_rx.lock().await;
        let mut vrx = voice_rx.lock().await;
        loop {
            let next = tokio::select! {
                biased;
                f = crx.recv() => f,
                f = vrx.recv() => f,
            };
            let Some(frame) = next else {
                break;
            };
            if write_frame(&mut writer, &frame).await.is_err() {
                break;
            }
        }
    });

    while let Ok(Some(frame)) = read_frame(&mut reader).await {
        match frame {
            IpcFrame::ControlJson(raw) => match serde_json::from_str::<IpcCommand>(&raw) {
                Ok(cmd) => {
                    dispatch_command(cmd, &engine, session.as_ref(), &tee_enabled, &ctrl_tx, &rx_voice_rate).await;
                }
                Err(e) => {
                    send_event(
                        &ctrl_tx,
                        &IpcEvent::Error {
                            message: format!("invalid IPC command JSON: {e}"),
                        },
                    );
                }
            },
            IpcFrame::TxVoicePcm {
                utterance_id,
                channels,
                sample_rate,
                pcm,
            } => {
                if let Err(e) =
                    engine.push_voice_pcm(utterance_id, sample_rate, u32::from(channels), &pcm)
                {
                    send_event(&ctrl_tx, &IpcEvent::Error { message: e });
                }
            }
            IpcFrame::TxVoiceEnd { utterance_id } => {
                engine.finish_voice_utterance(utterance_id);
            }
            IpcFrame::RxVoicePcm { .. } | IpcFrame::MixPcm { .. } => {}
        }
    }

    write_task.abort();
}

fn reply_admin(
    ctrl_tx: &mpsc::Sender<IpcFrame>,
    id: Option<String>,
    result: Result<Option<i64>, String>,
    ok_msg: &str,
) {
    match result {
        Ok(ban_id) => {
            if id.is_some() {
                send_event(
                    ctrl_tx,
                    &IpcEvent::AdminResult {
                        id,
                        ok: true,
                        message: ok_msg.to_string(),
                        ban_id,
                    },
                );
            }
        }
        Err(e) => {
            if id.is_some() {
                send_event(
                    ctrl_tx,
                    &IpcEvent::AdminResult {
                        id,
                        ok: false,
                        message: e,
                        ban_id: None,
                    },
                );
            } else {
                send_event(ctrl_tx, &IpcEvent::Error { message: e });
            }
        }
    }
}

async fn dispatch_command(
    cmd: IpcCommand,
    engine: &Arc<MediaEngine>,
    session: Option<&Arc<LiveSession>>,
    tee_enabled: &Arc<AtomicBool>,
    ctrl_tx: &mpsc::Sender<IpcFrame>,
    rx_voice_rate: &Arc<AtomicU32>,
) {
    match cmd {
        IpcCommand::Ping { id } => {
            send_event(ctrl_tx, &IpcEvent::Pong { id });
        }
        IpcCommand::Status { id } => {
            let snap = engine.snapshot();
            send_event(
                ctrl_tx,
                &IpcEvent::Status {
                    id,
                    ts_connected: session.is_some_and(|s| s.is_connected()),
                    ts_client_id: session.map_or(0, |s| s.client_id()),
                    ts_channel_id: session.map_or(0, |s| s.channel_id()),
                    native_opus: native_opus_available(),
                    playback: serde_json::to_value(snap).unwrap_or_default(),
                },
            );
        }
        IpcCommand::SendChat {
            id,
            target,
            target_id,
            body,
        } => {
            let res = if let Some(ts) = session {
                let t = match target.as_str() {
                    "client" => Target::Client {
                        id: target_id.unwrap_or(0),
                    },
                    "poke" => Target::Poke {
                        id: target_id.unwrap_or(0),
                    },
                    "server" => Target::Server,
                    _ => Target::Channel,
                };
                ts.send_text(t, &body)
                    .await
                    .map(|()| None)
                    .map_err(|e| format!("send_chat failed: {e}"))
            } else {
                Err("TeamSpeak is not configured.".into())
            };
            reply_admin(ctrl_tx, id, res, "Sent.");
        }
        IpcCommand::JoinChannel {
            id,
            channel_id,
            channel_name,
        } => {
            let res = if let Some(ts) = session {
                let cid = match channel_id {
                    Some(id_val) if id_val > 0 => Some(id_val),
                    _ => match channel_name {
                        Some(ref name) => ts.resolve_channel_id_by_name(name).await,
                        None => None,
                    },
                };
                match cid {
                    Some(cid) => {
                        if ts.join_channel(cid).await {
                            let self_clid = ts.client_id();
                            if self_clid > 0 {
                                send_event(
                                    ctrl_tx,
                                    &IpcEvent::TsClientMoved {
                                        client_id: self_clid,
                                        target_channel_id: cid,
                                    },
                                );
                            }
                            Ok(None)
                        } else {
                            Err(format!("Failed to join channel #{cid}."))
                        }
                    }
                    None => Err("Channel not found.".into()),
                }
            } else {
                Err("TeamSpeak is not connected.".into())
            };
            reply_admin(ctrl_tx, id, res, "Joined channel.");
        }
        IpcCommand::MoveClient {
            id,
            client_id,
            channel_id,
        } => {
            let res = if let Some(ts) = session {
                ts.move_client(client_id, channel_id)
                    .await
                    .map(|()| None)
                    .map_err(|e| format!("move_client failed: {e}"))
            } else {
                Err("TeamSpeak is not connected.".into())
            };
            reply_admin(ctrl_tx, id, res, "Moved client.");
        }
        IpcCommand::KickClient {
            id,
            client_id,
            from_server,
            message,
        } => {
            let res = if let Some(ts) = session {
                ts.kick_client_with_scope(client_id, from_server, &message)
                    .await
                    .map(|()| None)
                    .map_err(|e| format!("kick_client failed: {e}"))
            } else {
                Err("TeamSpeak is not connected.".into())
            };
            reply_admin(ctrl_tx, id, res, "Kicked client.");
        }
        IpcCommand::BanClient {
            id,
            client_id,
            uid,
            duration_seconds,
            reason,
        } => {
            let res = if let Some(ts) = session {
                ts.ban_target(client_id, uid.as_deref(), duration_seconds, &reason)
                    .await
                    .map_err(|e| format!("ban_client failed: {e}"))
            } else {
                Err("TeamSpeak is not connected.".into())
            };
            reply_admin(ctrl_tx, id, res, "Banned target.");
        }
        IpcCommand::UnbanClient { id, ban_id } => {
            let res = if let Some(ts) = session {
                ts.unban(ban_id)
                    .await
                    .map(|()| None)
                    .map_err(|e| format!("unban_client failed: {e}"))
            } else {
                Err("TeamSpeak is not connected.".into())
            };
            reply_admin(ctrl_tx, id, res, "Removed ban.");
        }
        IpcCommand::ListBans { id } => {
            let ev = if let Some(ts) = session {
                match ts.list_bans().await {
                    Ok(rows) => IpcEvent::Bans {
                        id,
                        ok: true,
                        error: None,
                        bans: rows
                            .into_iter()
                            .map(|b| BanInfo {
                                ban_id: b.ban_id,
                                ip: b.ip,
                                name: b.name,
                                uid: b.uid,
                                last_nickname: b.last_nickname,
                                created: b.created,
                                duration: b.duration,
                                invoker_name: b.invoker_name,
                                reason: b.reason,
                            })
                            .collect(),
                    },
                    Err(e) => IpcEvent::Bans {
                        id,
                        ok: false,
                        error: Some(e.to_string()),
                        bans: Vec::new(),
                    },
                }
            } else {
                IpcEvent::Bans {
                    id,
                    ok: false,
                    error: Some("TeamSpeak is not connected.".into()),
                    bans: Vec::new(),
                }
            };
            send_event(ctrl_tx, &ev);
        }
        IpcCommand::ModifyServerGroup {
            id,
            sgid,
            client_db_id,
            client_id,
            add,
        } => {
            let res = if let Some(ts) = session {
                ts.modify_server_group(sgid, client_db_id, client_id, add)
                    .await
                    .map(|()| None)
                    .map_err(|e| format!("modify_server_group failed: {e}"))
            } else {
                Err("TeamSpeak is not connected.".into())
            };
            reply_admin(
                ctrl_tx,
                id,
                res,
                if add {
                    "Added server group."
                } else {
                    "Removed server group."
                },
            );
        }
        IpcCommand::ListClients { id } => {
            let clients = if let Some(ts) = session {
                ts.list_clients()
                    .await
                    .into_iter()
                    .map(|c| ClientInfo {
                        id: c.id,
                        database_id: c.database_id,
                        uid: c.uid,
                        nickname: c.nickname,
                        channel_id: c.channel_id,
                        client_type: c.client_type as u8,
                        server_groups: c.server_groups,
                    })
                    .collect()
            } else {
                Vec::new()
            };
            send_event(ctrl_tx, &IpcEvent::Clients { id, clients });
        }
        IpcCommand::ListChannels { id } => {
            let channels = if let Some(ts) = session {
                ts.list_channels()
                    .await
                    .into_iter()
                    .map(|(cid, parent_id, name)| ChannelInfo {
                        id: cid,
                        name,
                        parent_id,
                    })
                    .collect()
            } else {
                Vec::new()
            };
            send_event(ctrl_tx, &IpcEvent::Channels { id, channels });
        }
        IpcCommand::ListServerGroups { id } => {
            let groups = if let Some(ts) = session {
                ts.list_server_groups()
                    .await
                    .into_iter()
                    .map(|g| ServerGroupInfo {
                        id: g.sgid,
                        name: g.name,
                    })
                    .collect()
            } else {
                Vec::new()
            };
            send_event(ctrl_tx, &IpcEvent::ServerGroups { id, groups });
        }
        IpcCommand::SetAway { playing } => {
            if let Some(ts) = session {
                let _ = ts.set_away(playing).await;
            }
        }
        IpcCommand::SetHud {
            client_description,
            channel_id,
            channel_topic,
            channel_description,
        } => {
            if let Some(ts) = session {
                let _ = ts
                    .update_hud(
                        client_description.as_deref(),
                        channel_id,
                        channel_topic.as_deref(),
                        channel_description.as_deref(),
                    )
                    .await;
            }
        }
        IpcCommand::Play {
            track_id,
            source,
            seek_seconds,
            audio_filter,
            max_seconds,
            crossfade_ms,
        } => {
            if let Err(e) = engine.play(
                track_id,
                source,
                seek_seconds,
                audio_filter,
                max_seconds,
                crossfade_ms,
            ) {
                send_event(ctrl_tx, &IpcEvent::Error { message: e });
            }
        }
        IpcCommand::Stop => engine.stop(),
        IpcCommand::Pause => {
            engine.pause();
        }
        IpcCommand::Resume => {
            engine.resume();
        }
        IpcCommand::Seek { seconds } => {
            if let Err(e) = engine.seek(seconds) {
                send_event(ctrl_tx, &IpcEvent::Error { message: e });
            }
        }
        IpcCommand::SetVolume { volume } => engine.set_volume(volume),
        IpcCommand::SetDuck {
            active,
            duck_volume,
        } => engine.set_duck(active, duck_volume),
        IpcCommand::SetRxVoiceConfig { sample_rate, .. } => {
            if sample_rate == 16_000 || sample_rate == 24_000 {
                rx_voice_rate.store(sample_rate, Ordering::SeqCst);
            } else {
                send_event(
                    ctrl_tx,
                    &IpcEvent::Error {
                        message: format!("unsupported rx voice sample rate: {sample_rate}"),
                    },
                );
            }
        }
        IpcCommand::FlushVoice => engine.flush_voice(),
        IpcCommand::SetIcecast { url } => {
            if let Err(e) = engine.set_icecast(url) {
                send_event(ctrl_tx, &IpcEvent::Error { message: e });
            }
        }
        IpcCommand::SetAudioTee { enabled } => {
            tee_enabled.store(enabled, Ordering::SeqCst);
        }
        IpcCommand::SetNickname { nickname } => {
            if let Some(ts) = session
                && let Err(e) = ts.set_nickname(&nickname).await
            {
                send_event(
                    ctrl_tx,
                    &IpcEvent::Error {
                        message: format!("set_nickname failed: {e}"),
                    },
                );
            }
        }
        IpcCommand::SetWhisperTarget {
            channels,
            clients,
            server_group_id,
            all_clients,
        } => {
            if let Some(ts) = session {
                let spec = WhisperSpec {
                    channels,
                    clients,
                    server_group_id,
                    all_clients,
                };
                let target = if spec.is_empty() { None } else { Some(spec) };
                if let Err(e) = ts.set_whisper_target(target).await {
                    send_event(
                        ctrl_tx,
                        &IpcEvent::Error {
                            message: format!("set_whisper_target failed: {e}"),
                        },
                    );
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn default_socket_path_matches_python_app() {
        assert_eq!(
            default_socket_path_from(Some(PathBuf::from("/run/user/1000"))),
            PathBuf::from("/run/user/1000/moneypenny/media.sock")
        );
        assert_eq!(
            default_socket_path_from(None),
            std::env::temp_dir().join("moneypenny").join("media.sock")
        );
    }
}
