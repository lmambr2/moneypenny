// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

use std::collections::{HashMap, HashSet};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, RwLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use mp_audio::{MIN_PCM_BOOST_PEAK, STT_TARGET_PEAK, normalize_pcm_for_stt, pcm_peak};
use mp_config::{MIN_LISTEN_WINDOW_MS, VoiceConfig, effective_duck_volume};
use tokio::sync::mpsc;

use crate::duplex::{self, Inbound};
use crate::duplex_pump::{DuplexPcmPump, downsample_48k_to_24k_mono};
use crate::duplex_text::accept_user_asr;
use crate::duplex_watch::{DuplexHealth, DuplexWatch, WatchAction, WatchState};
use crate::floor::{VoiceFloor, VoiceFloorController};
use crate::pipeline::{TranscriptOpts, VoicePipeline, VoiceTurnResult};
use crate::probe::{probe_http_stt, probe_http_tts};
use crate::silero::{HttpSileroVadClient, VadMode};
use crate::stt::HttpSttClient;
use crate::tts::HttpTtsClient;
use crate::vad::SilenceSegmenter;
use crate::watchword::{
    WatchwordOptions, extract_watchword_command, is_partial_safe_voice_command,
    normalize_voice_command,
};
use crate::{DuplexStatus, StreamSttResult, Utterance, VoiceStatus};

/// TeamSpeak music codec — never feed this to STT.
const CODEC_OPUS_MUSIC: u8 = 5;
/// Accumulate ~240 ms of 48 kHz mono s16le PCM before posting to `/asr/stream`.
const STREAM_CHUNK_BYTES: usize = 48_000 * 2 * 240 / 1000;
/// Window within which a trailing final matching an already-dispatched partial is deduped.
const PARTIAL_DEDUP_WINDOW: Duration = Duration::from_secs(5);

pub struct IngestResult {
    pub utterances: Vec<Utterance>,
    pub speech: bool,
    pub raw_peak: u32,
    /// Present when `streaming_stt` is enabled and a ~240 ms chunk is ready for `/asr/stream`.
    pub stream_chunk: Option<Vec<u8>>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum StreamTurnEvent {
    WakeDetected {
        client_id: i32,
        keyword: String,
    },
    PartialCommand {
        client_id: i32,
        text: String,
    },
    FinalTurn {
        client_id: i32,
        text: String,
        keyword: Option<String>,
        command_final: bool,
    },
}

struct Capture {
    decoder: Option<mp_audio::NativeOpus>,
    segmenters: HashMap<i32, SilenceSegmenter>,
    stream_buffers: HashMap<i32, Vec<u8>>,
    seen: HashSet<i32>,
    energy_threshold: f64,
    use_silero: bool,
    streaming_stt: bool,
}

pub struct VoiceRuntime {
    config: RwLock<VoiceConfig>,
    aliases: RwLock<HashMap<String, String>>,
    active: AtomicBool,
    inbound: AtomicU64,
    pipeline: Mutex<VoicePipeline>,
    capture: Mutex<Capture>,
    vad_mode: RwLock<VadMode>,
    silero_http: RwLock<Option<Arc<HttpSileroVadClient>>>,
    stream_fired_partial: Mutex<HashMap<i32, (String, Instant)>>,
    floor: Mutex<VoiceFloorController>,
    watch: Mutex<DuplexWatch>,
    duplex_health: Mutex<Option<DuplexHealth>>,
    talker_tx: Mutex<Option<mpsc::UnboundedSender<Vec<u8>>>>,
    #[allow(clippy::type_complexity)]
    send_opus: Mutex<Option<Arc<dyn Fn(Vec<u8>) + Send + Sync>>>,
    pump: Mutex<DuplexPcmPump>,
    encoder: Mutex<Option<mp_audio::NativeOpus>>,
    duplex_started: AtomicBool,
}

impl VoiceRuntime {
    pub fn from_config(cfg: VoiceConfig, aliases: HashMap<String, String>) -> Arc<Self> {
        let mut cfg = cfg;
        cfg.listen_window_ms = cfg.listen_window_ms.max(MIN_LISTEN_WINDOW_MS);
        let pipeline = VoicePipeline::from_config(&cfg, aliases.clone());
        let vad_mode = VadMode::from_config(&cfg.vad_backend, &cfg.vad_url);
        let rt = Arc::new(Self {
            config: RwLock::new(cfg.clone()),
            aliases: RwLock::new(aliases),
            active: AtomicBool::new(false),
            inbound: AtomicU64::new(0),
            pipeline: Mutex::new(pipeline),
            capture: Mutex::new(Capture {
                decoder: None,
                segmenters: HashMap::new(),
                stream_buffers: HashMap::new(),
                seen: HashSet::new(),
                energy_threshold: cfg.energy_threshold,
                use_silero: vad_mode != VadMode::Energy,
                streaming_stt: cfg.streaming_stt,
            }),
            vad_mode: RwLock::new(vad_mode),
            silero_http: RwLock::new(None),
            stream_fired_partial: Mutex::new(HashMap::new()),
            floor: Mutex::new(VoiceFloorController::default()),
            watch: Mutex::new(DuplexWatch::default()),
            duplex_health: Mutex::new(None),
            talker_tx: Mutex::new(None),
            send_opus: Mutex::new(None),
            pump: Mutex::new(DuplexPcmPump::default()),
            encoder: Mutex::new(open_talker_encoder()),
            duplex_started: AtomicBool::new(false),
        });
        rt.reconfigure();
        rt
    }

    pub async fn synthesize_sentence(&self, sentence: &str) -> Option<Vec<u8>> {
        let cfg = self.config();
        if cfg.tts_url.trim().is_empty() || sentence.trim().is_empty() {
            return None;
        }
        let tts = HttpTtsClient::new(&cfg.tts_url, &cfg.tts_voice);
        tts.synthesize(sentence)
            .await
            .ok()
            .map(|(audio, _)| audio)
            .filter(|a| !a.is_empty())
    }

    /// One wav for a finished reply. Used when the token stream produced no sentences.
    pub async fn synthesize_reply(&self, reply: &str) -> Option<Vec<u8>> {
        use crate::speak::tts_speak_chunks;
        use crate::watchword::{should_speak_voice_reply, voice_spoken_line};
        let cfg = self.config();
        if cfg.tts_url.trim().is_empty() {
            return None;
        }
        let spoken = voice_spoken_line(Some(reply));
        let chunks = spoken
            .map(|s| vec![s])
            .unwrap_or_else(|| tts_speak_chunks(reply));
        let tts = HttpTtsClient::new(&cfg.tts_url, &cfg.tts_voice);
        let mut audio_all = Vec::new();
        for tts_text in chunks {
            if tts_text.is_empty() || !should_speak_voice_reply(&tts_text, 900) {
                continue;
            }
            match tts.synthesize(&tts_text).await {
                Ok((audio, _)) => audio_all.extend(audio),
                Err(e) => {
                    tracing::warn!(error = %e, "Voice: TTS failed");
                    break;
                }
            }
        }
        if audio_all.is_empty() {
            None
        } else {
            Some(audio_all)
        }
    }

    pub fn config(&self) -> VoiceConfig {
        self.config.read().expect("voice cfg").clone()
    }

    pub fn is_active(&self) -> bool {
        self.active.load(Ordering::SeqCst)
    }

    pub fn inbound_packets(&self) -> u64 {
        self.inbound.load(Ordering::SeqCst)
    }

    pub fn duck_volume(&self) -> u32 {
        let c = self.config();
        effective_duck_volume(c.karaoke_mode, c.duck_music_volume)
    }

    pub fn apply(&self, cfg: VoiceConfig) {
        let mut cfg = cfg;
        cfg.listen_window_ms = cfg.listen_window_ms.max(MIN_LISTEN_WINDOW_MS);
        let prev = self.config();
        let rebuild = needs_pipeline_rebuild(&prev, &cfg);
        *self.config.write().expect("voice cfg") = cfg;
        if rebuild {
            self.reconfigure();
        }
    }

    /// Live karaoke on/off — does not restart STT/TTS.
    pub fn set_karaoke_mode(&self, on: bool) {
        self.config.write().expect("voice cfg").karaoke_mode = on;
    }

    pub fn karaoke_mode(&self) -> bool {
        self.config().karaoke_mode
    }

    pub fn set_aliases(&self, aliases: HashMap<String, String>) {
        *self.aliases.write().expect("aliases") = aliases;
        self.reconfigure();
    }

    fn reconfigure(&self) {
        let cfg = self.config();
        let aliases = self.aliases.read().expect("aliases").clone();
        let active = cfg.enabled && !cfg.stt_url.trim().is_empty();
        self.active.store(active, Ordering::SeqCst);
        let vad_mode = VadMode::from_config(&cfg.vad_backend, &cfg.vad_url);
        *self.vad_mode.write().expect("vad_mode") = vad_mode;
        *self.silero_http.write().expect("silero_http") = if vad_mode == VadMode::SileroHttp {
            Some(Arc::new(HttpSileroVadClient::new(&cfg.vad_url)))
        } else {
            None
        };
        *self.pipeline.lock().expect("pipe") = VoicePipeline::from_config(&cfg, aliases);
        self.stream_fired_partial.lock().expect("partial").clear();
        let mut cap = self.capture.lock().expect("cap");
        cap.segmenters.clear();
        cap.stream_buffers.clear();
        cap.seen.clear();
        cap.use_silero = vad_mode != VadMode::Energy;
        cap.streaming_stt = cfg.streaming_stt;
        cap.energy_threshold = if cfg.energy_threshold > 0.0 {
            cfg.energy_threshold
        } else {
            200.0
        };
        cap.decoder = if active {
            match mp_audio::NativeOpus::new(48_000, 1) {
                Ok(d) => Some(d),
                Err(e) => {
                    tracing::warn!(error = %e, "Voice: opus decoder unavailable");
                    None
                }
            }
        } else {
            None
        };
        if cfg.enabled && cfg.stt_url.trim().is_empty() {
            tracing::warn!("Voice enabled but no sttUrl configured — voice loop inactive");
        } else if active {
            tracing::info!(
                stt = %cfg.stt_url,
                tts = %cfg.tts_url,
                watchword = %cfg.watchword,
                energy = cfg.energy_threshold,
                vad = vad_mode.as_str(),
                streaming_stt = cfg.streaming_stt,
                "Voice pipeline enabled"
            );
        } else {
            tracing::info!("Voice pipeline disabled");
        }
    }

    pub fn vad_mode(&self) -> VadMode {
        *self.vad_mode.read().expect("vad_mode")
    }

    pub fn any_armed(&self) -> bool {
        self.pipeline.lock().expect("pipe").any_armed()
    }

    pub fn on_client_leave(&self, client_id: i32) {
        let mut cap = self.capture.lock().expect("cap");
        cap.segmenters.remove(&client_id);
        cap.stream_buffers.remove(&client_id);
        cap.seen.remove(&client_id);
        drop(cap);
        self.stream_fired_partial
            .lock()
            .expect("partial")
            .remove(&client_id);
        self.pipeline.lock().expect("pipe").disarm(client_id);
    }

    /// Decode inbound Opus, run active VAD (`energy` or `silero`), and emit
    /// completed utterances and/or streaming STT PCM chunks.
    pub fn ingest_opus(
        &self,
        client_id: i32,
        opus: &[u8],
        self_id: i32,
        codec: u8,
    ) -> Option<IngestResult> {
        if !self.is_active() {
            return None;
        }
        if self_id > 0 && client_id == self_id {
            return None;
        }
        if codec == CODEC_OPUS_MUSIC {
            return None;
        }
        self.inbound.fetch_add(1, Ordering::SeqCst);

        let mut cap = self.capture.lock().expect("cap");
        if !cap.seen.contains(&client_id) {
            cap.seen.insert(client_id);
            tracing::info!(
                client_id,
                codec,
                bytes = opus.len(),
                "Voice: first inbound packet"
            );
        }
        let dec = cap.decoder.as_mut()?;
        let decoded = dec.decode_voice(opus).ok()?;
        if !decoded.ok {
            return None;
        }
        let pcm = decoded.pcm;
        self.forward_user_pcm(&pcm);
        let raw_peak = pcm_peak(&pcm).unwrap_or(0);
        let speech = raw_peak >= MIN_PCM_BOOST_PEAK;
        let pcm_stt = normalize_pcm_for_stt(&pcm, STT_TARGET_PEAK, 120.0, MIN_PCM_BOOST_PEAK)
            .unwrap_or_else(|_| pcm.clone());

        let threshold = cap.energy_threshold;
        let use_silero = cap.use_silero;
        let streaming_stt = cap.streaming_stt;
        let now = Instant::now();
        let mut utterances = Vec::new();
        // Another speaker's pause has to close even while this packet is in flight.
        // Collect first: polling and pushing the same map entry alias.
        let stale: Vec<(i32, Vec<u8>)> = cap
            .segmenters
            .iter_mut()
            .filter(|(id, _)| **id != client_id)
            .filter_map(|(id, seg)| seg.poll_idle(now).map(|pcm| (*id, pcm)))
            .collect();
        for (id, pcm) in stale {
            utterances.push(utterance_from(id, pcm));
        }
        let seg = cap
            .segmenters
            .entry(client_id)
            .or_insert_with(|| SilenceSegmenter::for_teamspeak_with_backend(threshold, use_silero));
        for pcm in seg.push(&pcm_stt) {
            utterances.push(utterance_from(client_id, pcm));
        }

        let stream_chunk = if streaming_stt {
            let buf = cap.stream_buffers.entry(client_id).or_default();
            buf.extend_from_slice(&pcm_stt);
            if buf.len() >= STREAM_CHUNK_BYTES {
                Some(std::mem::take(buf))
            } else {
                None
            }
        } else {
            None
        };
        drop(cap);
        Some(IngestResult {
            utterances,
            speech,
            raw_peak,
            stream_chunk,
        })
    }

    /// Optional HTTP Silero VAD probe for a PCM chunk (returns `None` when
    /// unconfigured or unreachable so callers stay fail-open on local gating).
    pub async fn score_silero_http(&self, client_id: i32, pcm: &[u8]) -> Option<f32> {
        let client = self.silero_http.read().expect("silero_http").clone()?;
        client.score_pcm(client_id, pcm, 48_000, 1).await
    }

    /// Turn an incremental `/asr/stream` response into zero or more actionable events,
    /// firing safe partial commands early and deduplicating the matching final.
    pub fn process_stream_result(
        &self,
        client_id: i32,
        res: &StreamSttResult,
    ) -> Vec<StreamTurnEvent> {
        if res.error.is_some() {
            return Vec::new();
        }
        let cfg = self.config();
        let watchword = if cfg.watchword.trim().is_empty() {
            "moneypenny".to_string()
        } else {
            cfg.watchword.clone()
        };
        let ww_lower = watchword.to_ascii_lowercase();
        let mut events = Vec::new();

        let kws_detected = res.keyword.as_deref().is_some_and(|kw| {
            let k = kw.to_ascii_lowercase();
            k == ww_lower || k.contains(&ww_lower)
        });
        if kws_detected && let Some(ref kw) = res.keyword {
            events.push(StreamTurnEvent::WakeDetected {
                client_id,
                keyword: kw.clone(),
            });
        }

        let armed = self.pipeline.lock().expect("pipe").is_armed(client_id);
        let aliases = self.aliases.read().expect("aliases").clone();

        // Check partial text for an immediately safe transport command.
        if !res.partial.trim().is_empty() && res.final_text.is_none() {
            let candidate =
                self.extract_stream_command(&res.partial, &watchword, &cfg, armed, kws_detected);
            if let Some(cmd_raw) = candidate {
                let norm = normalize_voice_command(&cmd_raw);
                if !norm.is_empty() && is_partial_safe_voice_command(&norm, &aliases) {
                    let now = Instant::now();
                    let mut fired = self.stream_fired_partial.lock().expect("partial");
                    let already = fired.get(&client_id).is_some_and(|(prev, at)| {
                        *prev == norm && now.saturating_duration_since(*at) < PARTIAL_DEDUP_WINDOW
                    });
                    if !already {
                        fired.insert(client_id, (norm, now));
                        events.push(StreamTurnEvent::PartialCommand {
                            client_id,
                            text: res.partial.trim().to_string(),
                        });
                    }
                }
            }
        }

        if let Some(ref final_text) = res.final_text {
            let trimmed = final_text.trim();
            if !trimmed.is_empty() {
                let prev = self
                    .stream_fired_partial
                    .lock()
                    .expect("partial")
                    .remove(&client_id);
                let deduped = if let Some((prev_norm, at)) = prev
                    && Instant::now().saturating_duration_since(at) < PARTIAL_DEDUP_WINDOW
                {
                    let final_cmd = self
                        .extract_stream_command(trimmed, &watchword, &cfg, armed, kws_detected)
                        .map(|c| normalize_voice_command(&c))
                        .unwrap_or_else(|| normalize_voice_command(trimmed));
                    final_cmd == prev_norm
                } else {
                    false
                };
                if !deduped {
                    events.push(StreamTurnEvent::FinalTurn {
                        client_id,
                        text: trimmed.to_string(),
                        keyword: res.keyword.clone(),
                        command_final: res.command_final,
                    });
                }
            }
        }

        events
    }

    fn extract_stream_command(
        &self,
        text: &str,
        watchword: &str,
        cfg: &VoiceConfig,
        armed: bool,
        kws_detected: bool,
    ) -> Option<String> {
        let m = extract_watchword_command(
            text,
            watchword,
            WatchwordOptions {
                armed: armed || !cfg.require_watchword,
                kws_detected,
                text_wake_fallback: cfg.text_wake_fallback,
            },
        );
        if m.matched && !m.command.trim().is_empty() {
            Some(m.command)
        } else {
            None
        }
    }

    /// Post a 48 kHz mono PCM chunk to `/asr/stream` and return any resulting events.
    pub async fn feed_stream_chunk(&self, client_id: i32, pcm: &[u8]) -> Vec<StreamTurnEvent> {
        let url = self.config().stt_url;
        if url.trim().is_empty() || pcm.is_empty() {
            return Vec::new();
        }
        let profile = self.stt_profile();
        let res = HttpSttClient::new(url)
            .feed_stream(client_id, pcm, 48_000, 1, profile)
            .await;
        self.process_stream_result(client_id, &res)
    }

    pub async fn extend_stream_command(&self, client_id: i32) -> bool {
        let url = self.config().stt_url;
        if url.trim().is_empty() {
            return false;
        }
        HttpSttClient::new(url).extend_command_mode(client_id).await
    }

    pub async fn clear_stream_buffer(&self, client_id: i32) -> bool {
        let url = self.config().stt_url;
        if url.trim().is_empty() {
            return false;
        }
        HttpSttClient::new(url).clear_command_buffer(client_id).await
    }

    pub async fn reset_stream_client(&self, client_id: i32) {
        let url = self.config().stt_url;
        if url.trim().is_empty() {
            return;
        }
        HttpSttClient::new(url).reset_stream(client_id).await;
    }

    /// Close turns that have been quiet for the hangover. TeamSpeak does not
    /// send silence, so this has to run on a timer.
    pub fn poll_idle_utterances(&self) -> Vec<Utterance> {
        if !self.is_active() {
            return Vec::new();
        }
        let now = Instant::now();
        let mut cap = self.capture.lock().expect("cap");
        let mut out = Vec::new();
        for (client_id, seg) in cap.segmenters.iter_mut() {
            if let Some(pcm) = seg.poll_idle(now) {
                out.push(utterance_from(*client_id, pcm));
            }
        }
        out
    }

    pub async fn transcribe(&self, u: &Utterance) -> String {
        self.transcribe_ex(u).await.0
    }

    pub async fn transcribe_ex(&self, u: &Utterance) -> (String, Option<String>) {
        let url = self.config().stt_url;
        if url.trim().is_empty() {
            return (String::new(), None);
        }
        let profile = self.stt_profile();
        HttpSttClient::new(url).transcribe_profile(u, profile).await
    }

    fn stt_profile(&self) -> Option<&'static str> {
        if self.config().mode != "duplex" {
            return None;
        }
        match self.watch.lock().expect("watch").state {
            WatchState::FallbackCascaded | WatchState::FallbackRtf => Some("cascaded"),
            _ => Some("wake"),
        }
    }

    /// True while the Talker pump owns the 20 ms slot.
    pub fn blocks_player_voice(&self) -> bool {
        !self.floor.lock().expect("floor").player_sends()
    }

    pub fn set_floor(&self, name: &str) {
        self.floor.lock().expect("floor").set_named(name);
    }

    pub fn set_opus_sender(&self, send: Arc<dyn Fn(Vec<u8>) + Send + Sync>) {
        *self.send_opus.lock().expect("opus") = Some(send);
    }

    pub fn note_watchword(&self) {
        if self.config().mode != "duplex" {
            return;
        }
        let loaded = self
            .duplex_health
            .lock()
            .expect("health")
            .as_ref()
            .and_then(|h| h.loaded)
            .unwrap_or(false);
        let actions = self.watch.lock().expect("watch").on_watchword(loaded);
        self.spawn_actions(actions);
    }

    /// Whisper final only. Mute the Talker and take the Piper floor.
    pub fn note_user_final(&self, text: &str) {
        if self.config().mode != "duplex" {
            return;
        }
        if self.watch.lock().expect("watch").state != WatchState::ArmedDuplex {
            return;
        }
        if accept_user_asr(text).is_empty() {
            return;
        }
        self.floor.lock().expect("floor").set(VoiceFloor::PiperAck);
        self.spawn_actions(vec![WatchAction::MuteOut]);
    }

    pub fn on_piper_finished(&self) {
        let mut floor = self.floor.lock().expect("floor");
        if floor.floor == VoiceFloor::PiperAck {
            floor.set(VoiceFloor::Music);
        }
    }

    pub fn on_channel_humans(&self, humans: u32) {
        if humans > 0 || self.config().mode != "duplex" {
            return;
        }
        let loaded = self
            .duplex_health
            .lock()
            .expect("health")
            .as_ref()
            .and_then(|h| h.loaded)
            .unwrap_or(false);
        let actions = self.watch.lock().expect("watch").on_empty_channel(loaded);
        self.spawn_actions(actions);
    }

    /// Health poll plus the PCM socket. No-op without a tokio runtime.
    pub fn spawn_supervisor(self: &Arc<Self>, set_resident: Arc<dyn Fn(bool) + Send + Sync>) {
        if self.duplex_started.swap(true, Ordering::SeqCst) {
            return;
        }
        let Ok(handle) = tokio::runtime::Handle::try_current() else {
            self.duplex_started.store(false, Ordering::SeqCst);
            return;
        };
        let this = Arc::clone(self);
        handle.spawn(async move {
            let http = reqwest::Client::new();
            let mut tick = tokio::time::interval(Duration::from_secs(2));
            let mut saw_duplex = false;
            loop {
                tick.tick().await;
                this.poll_duplex(&http, &set_resident, &mut saw_duplex)
                    .await;
            }
        });
    }

    async fn poll_duplex(
        self: &Arc<Self>,
        http: &reqwest::Client,
        set_resident: &Arc<dyn Fn(bool) + Send + Sync>,
        saw_duplex: &mut bool,
    ) {
        let cfg = self.config();
        if cfg.mode != "duplex" || cfg.duplex_url.trim().is_empty() {
            *saw_duplex = false;
            set_resident(false);
            *self.duplex_health.lock().expect("health") = None;
            *self.talker_tx.lock().expect("tx") = None;
            return;
        }
        if !*saw_duplex {
            self.watch.lock().expect("watch").on_operator_set_duplex();
            *saw_duplex = true;
            self.ensure_pcm_link(&cfg.duplex_url);
        }
        if self.watch.lock().expect("watch").state == WatchState::ArmedDuplex && !self.any_armed() {
            self.watch.lock().expect("watch").on_listen_expired();
        }
        let health = duplex::fetch_health(http, &cfg.duplex_url).await;
        set_resident(health.ok && health.loaded == Some(true));
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_millis() as u64)
            .unwrap_or(0);
        let actions = self.watch.lock().expect("watch").apply_health(&health, now);
        *self.duplex_health.lock().expect("health") = Some(health);
        self.run_actions(http, &cfg.duplex_url, actions).await;
    }

    fn ensure_pcm_link(self: &Arc<Self>, base: &str) {
        if self.talker_tx.lock().expect("tx").is_some() {
            return;
        }
        let (out_tx, out_rx) = mpsc::unbounded_channel();
        let (in_tx, mut in_rx) = mpsc::unbounded_channel();
        *self.talker_tx.lock().expect("tx") = Some(out_tx);
        let base = base.to_string();
        tokio::spawn(async move {
            duplex::run_pcm_link(&base, out_rx, in_tx).await;
        });
        let this = Arc::clone(self);
        tokio::spawn(async move {
            while let Some(frame) = in_rx.recv().await {
                this.on_talker_frame(frame);
            }
            *this.talker_tx.lock().expect("tx") = None;
        });
    }

    fn on_talker_frame(&self, frame: Inbound) {
        if self.encoder.lock().expect("enc").is_none() {
            return;
        }
        if let Some(speaking) = frame.speaking {
            self.floor
                .lock()
                .expect("floor")
                .on_talker_speaking(speaking);
        }
        if let Some(pcm) = frame.pcm {
            self.send_talker_pcm(&pcm);
        }
        if let Some(caption) = frame.caption {
            tracing::debug!(caption = %caption.chars().take(80).collect::<String>(), "Voice: Talker caption");
        }
    }

    fn send_talker_pcm(&self, mono24k: &[u8]) {
        let allows = self.floor.lock().expect("floor").talker_sends();
        let frames = self.pump.lock().expect("pump").push(mono24k, allows);
        let Some(send) = self.send_opus.lock().expect("opus").clone() else {
            return;
        };
        let mut enc = self.encoder.lock().expect("enc");
        let Some(enc) = enc.as_mut() else {
            return;
        };
        for frame in frames {
            if let Ok(opus) = enc.encode(&frame) {
                send(opus);
            }
        }
    }

    fn forward_user_pcm(&self, pcm: &[u8]) {
        if self.watch.lock().expect("watch").state != WatchState::ArmedDuplex {
            return;
        }
        let mono = downsample_48k_to_24k_mono(pcm, 1);
        if mono.len() < 2 {
            return;
        }
        if let Some(tx) = self.talker_tx.lock().expect("tx").as_ref() {
            let _ = tx.send(mono);
        }
    }

    fn spawn_actions(&self, actions: Vec<WatchAction>) {
        if actions.is_empty() {
            return;
        }
        let url = self.config().duplex_url;
        if url.trim().is_empty() {
            return;
        }
        let Ok(handle) = tokio::runtime::Handle::try_current() else {
            return;
        };
        handle.spawn(async move {
            let http = reqwest::Client::new();
            for action in actions {
                let op = match action {
                    WatchAction::Warm => "warm",
                    WatchAction::Unload => "unload",
                    WatchAction::MuteOut => "mute_out",
                };
                let _ = duplex::post_control(&http, &url, op).await;
            }
        });
    }

    async fn run_actions(&self, http: &reqwest::Client, url: &str, actions: Vec<WatchAction>) {
        for action in actions {
            let op = match action {
                WatchAction::Warm => "warm",
                WatchAction::Unload => "unload",
                WatchAction::MuteOut => "mute_out",
            };
            let _ = duplex::post_control(http, url, op).await;
        }
    }

    pub async fn handle_transcript<F, Fut>(
        &self,
        transcript: &str,
        speaker_client_id: i32,
        opts: TranscriptOpts,
        execute: F,
    ) -> VoiceTurnResult
    where
        F: FnOnce(String) -> Fut,
        Fut: std::future::Future<Output = Option<String>>,
    {
        use crate::pipeline::VoiceGate;
        use crate::watchword::is_playback_control_reply;

        let gate = {
            let pipe = self.pipeline.lock().expect("pipe");
            pipe.gate(transcript, speaker_client_id, &opts)
        };
        match gate {
            VoiceGate::Ignored => VoiceTurnResult::default(),
            VoiceGate::WatchwordOnly => VoiceTurnResult {
                watchword_only: true,
                ..Default::default()
            },
            VoiceGate::Command(cmd) => {
                let reply = execute(cmd.clone()).await;
                {
                    let pipe = self.pipeline.lock().expect("pipe");
                    // A play leaves the window open so the next person can correct it.
                    if is_playback_control_reply(reply.as_deref()) {
                        pipe.disarm(speaker_client_id);
                    } else if reply.is_some() {
                        pipe.arm(speaker_client_id);
                    }
                }
                let cfg = self.config();
                let should_speak = opts.speak.unwrap_or(true);
                let mut tts_bytes = 0;
                let mut tts_audio = None;
                if should_speak && cfg.respond_with_voice
                    && let Some(ref r) = reply
                        && let Some(audio) = self.synthesize_reply(r).await {
                            tts_bytes = audio.len();
                            tts_audio = Some(audio);
                        }
                VoiceTurnResult {
                    reply,
                    watchword_only: false,
                    tts_bytes,
                    tts_audio,
                    command: Some(cmd),
                }
            }
        }
    }

    pub async fn status(&self) -> VoiceStatus {
        let cfg = self.config();
        let vad_mode = self.vad_mode();
        let silero_client = self.silero_http.read().expect("silero_http").clone();
        let (stt_available, tts_available, silero_http_ok) = tokio::join!(
            async {
                if cfg.stt_url.trim().is_empty() {
                    false
                } else {
                    probe_http_stt(&cfg.stt_url, Duration::from_secs(10)).await
                }
            },
            async {
                if cfg.tts_url.trim().is_empty() {
                    false
                } else {
                    probe_http_tts(&cfg.tts_url, &cfg.tts_voice, Duration::from_secs(15)).await
                }
            },
            async {
                match silero_client {
                    Some(c) => c.probe().await,
                    None => false,
                }
            }
        );
        let vad_active = match vad_mode {
            VadMode::Energy => "energy",
            VadMode::SileroAdaptive => "silero-adaptive",
            VadMode::SileroHttp if silero_http_ok => "silero-http",
            VadMode::SileroHttp => "silero-adaptive",
        };
        VoiceStatus {
            enabled: cfg.enabled,
            active: self.is_active(),
            stt_url: cfg.stt_url,
            tts_url: cfg.tts_url,
            tts_voice: cfg.tts_voice,
            respond_with_voice: cfg.respond_with_voice,
            stt_available,
            tts_available,
            energy_threshold: cfg.energy_threshold,
            watchword: cfg.watchword,
            require_watchword: cfg.require_watchword,
            inbound_packets: self.inbound_packets(),
            duck_music_on_speech: cfg.duck_music_on_speech,
            text_wake_fallback: cfg.text_wake_fallback,
            vad_backend: cfg.vad_backend,
            vad_active: vad_active.into(),
            streaming_stt: cfg.streaming_stt,
            mode: if cfg.mode == "duplex" {
                "duplex".into()
            } else {
                "cascaded".into()
            },
            floor: self.floor.lock().expect("floor").floor.as_str().into(),
            wake: self.watch.lock().expect("watch").state.as_str().into(),
            duplex: self
                .duplex_health
                .lock()
                .expect("health")
                .as_ref()
                .map(|h| DuplexStatus {
                    ok: h.ok,
                    loaded: h.loaded.unwrap_or(false),
                    engine: h.engine.clone(),
                    realtime: h.realtime,
                    rtf: h.rtf,
                    vram_mb: h.vram_mb,
                }),
        }
    }
}

fn open_talker_encoder() -> Option<mp_audio::NativeOpus> {
    match mp_audio::NativeOpus::new(48_000, 2) {
        Ok(enc) => Some(enc),
        Err(e) => {
            tracing::warn!(error = %e, "Voice: duplex Opus pump unavailable");
            None
        }
    }
}

fn utterance_from(client_id: i32, pcm: Vec<u8>) -> Utterance {
    let duration_ms = pcm_duration_ms(&pcm, 48_000, 1);
    Utterance {
        speaker_client_id: client_id,
        speaker_uid: Some(format!("clid:{client_id}")),
        pcm,
        sample_rate: 48_000,
        channels: 1,
        duration_ms,
    }
}

fn pcm_duration_ms(pcm: &[u8], sample_rate: u32, channels: u32) -> f64 {
    let ch = channels.max(1) as f64;
    let samples = (pcm.len() as f64) / 2.0 / ch;
    samples / sample_rate as f64 * 1000.0
}

fn needs_pipeline_rebuild(prev: &VoiceConfig, next: &VoiceConfig) -> bool {
    prev.enabled != next.enabled
        || prev.stt_url != next.stt_url
        || prev.tts_url != next.tts_url
        || prev.tts_voice != next.tts_voice
        || prev.watchword != next.watchword
        || prev.require_watchword != next.require_watchword
        || prev.vad_backend != next.vad_backend
        || prev.vad_url != next.vad_url
        || prev.streaming_stt != next.streaming_stt
        || prev.energy_threshold != next.energy_threshold
        || prev.listen_window_ms != next.listen_window_ms
        || prev.text_wake_fallback != next.text_wake_fallback
}

#[cfg(test)]
mod tests {
    use super::*;

    fn test_runtime(vad_backend: &str, vad_url: &str, streaming_stt: bool) -> Arc<VoiceRuntime> {
        let cfg = VoiceConfig {
            enabled: true,
            stt_url: "http://127.0.0.1:9000".into(),
            watchword: "moneypenny".into(),
            require_watchword: true,
            vad_backend: vad_backend.into(),
            vad_url: vad_url.into(),
            streaming_stt,
            ..Default::default()
        };
        VoiceRuntime::from_config(cfg, HashMap::new())
    }

    #[test]
    fn vad_mode_switches_cleanly_on_apply() {
        let rt = test_runtime("energy", "", false);
        assert_eq!(rt.vad_mode(), VadMode::Energy);

        let mut cfg = rt.config();
        cfg.vad_backend = "silero".into();
        rt.apply(cfg.clone());
        assert_eq!(rt.vad_mode(), VadMode::SileroAdaptive);

        cfg.vad_url = "http://127.0.0.1:9123".into();
        rt.apply(cfg);
        assert_eq!(rt.vad_mode(), VadMode::SileroHttp);
    }

    #[test]
    fn streaming_fires_safe_partial_and_dedupes_matching_final() {
        let rt = test_runtime("silero", "", true);

        let partial_res = StreamSttResult {
            partial: "moneypenny pause".into(),
            final_text: None,
            speaking: true,
            keyword: Some("moneypenny".into()),
            listening: Some("command".into()),
            command_final: false,
            error: None,
        };
        let events = rt.process_stream_result(7, &partial_res);
        assert!(events.contains(&StreamTurnEvent::WakeDetected {
            client_id: 7,
            keyword: "moneypenny".into(),
        }));
        assert!(events.contains(&StreamTurnEvent::PartialCommand {
            client_id: 7,
            text: "moneypenny pause".into(),
        }));

        // Duplicate partial in same utterance is ignored.
        let repeat_events = rt.process_stream_result(7, &partial_res);
        assert!(
            !repeat_events
                .iter()
                .any(|e| matches!(e, StreamTurnEvent::PartialCommand { .. }))
        );

        // Trailing final with same normalized command is deduplicated.
        let final_res = StreamSttResult {
            partial: String::new(),
            final_text: Some("Moneypenny pause.".into()),
            speaking: false,
            keyword: None,
            listening: Some("passive".into()),
            command_final: true,
            error: None,
        };
        let final_events = rt.process_stream_result(7, &final_res);
        assert!(
            final_events.is_empty(),
            "expected matching final to be deduplicated, got: {final_events:?}"
        );
    }

    #[test]
    fn streaming_holds_unsafe_partial_until_final() {
        let rt = test_runtime("silero", "", true);

        let partial_res = StreamSttResult {
            partial: "moneypenny play".into(),
            final_text: None,
            speaking: true,
            keyword: None,
            listening: Some("command".into()),
            command_final: false,
            error: None,
        };
        assert!(rt.process_stream_result(9, &partial_res).is_empty());

        let final_res = StreamSttResult {
            partial: String::new(),
            final_text: Some("moneypenny play neon waves".into()),
            speaking: false,
            keyword: None,
            listening: Some("passive".into()),
            command_final: true,
            error: None,
        };
        let events = rt.process_stream_result(9, &final_res);
        assert_eq!(
            events,
            vec![StreamTurnEvent::FinalTurn {
                client_id: 9,
                text: "moneypenny play neon waves".into(),
                keyword: None,
                command_final: true,
            }]
        );
    }
}
