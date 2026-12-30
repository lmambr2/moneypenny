// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Binary + JSON Unix Domain Socket IPC framing between `moneypenny-media` (Rust)
//! and `moneypenny-app` (Python).
//!
//! Wire format: `[u32 BE length][u8 frame_type][payload]`
//! - `0x01`: UTF-8 JSON control message (`IpcCommand` / `IpcEvent`)
//! - `0x02`: RX voice PCM (Rust -> Python): `[i32 BE speaker_clid][u8 flags][s16le mono PCM]`
//!   bit0 = DTX, bit1 = 24 kHz (else 16 kHz), bit2 = whisper.
//! - `0x03`: TX voice PCM (Python -> Rust): `[u32 BE utterance_id][u8 channels][u32 BE sample_rate][s16le PCM]`
//! - `0x04`: TX voice utterance end (Python -> Rust): `[u32 BE utterance_id]`

use serde::{Deserialize, Serialize};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};

pub const FRAME_CONTROL_JSON: u8 = 0x01;
pub const FRAME_RX_VOICE_PCM: u8 = 0x02;
pub const FRAME_TX_VOICE_PCM: u8 = 0x03;
pub const FRAME_TX_VOICE_END: u8 = 0x04;
pub const FRAME_MIX_PCM: u8 = 0x05;

pub const MAX_FRAME_BYTES: usize = 1024 * 1024; // 1 MiB hard cap

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum IpcFrame {
    ControlJson(String),
    RxVoicePcm {
        speaker_id: i32,
        dtx: bool,
        sample_rate: u32,
        is_whisper: bool,
        pcm_16k: Vec<u8>,
    },
    TxVoicePcm {
        utterance_id: u32,
        channels: u8,
        sample_rate: u32,
        pcm: Vec<u8>,
    },
    TxVoiceEnd {
        utterance_id: u32,
    },
    MixPcm {
        pcm_48k: Vec<u8>,
    },
}

fn default_true() -> bool {
    true
}

/// Control commands sent from `moneypenny-app` (Python) to `moneypenny-media` (Rust).
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "cmd", rename_all = "snake_case")]
pub enum IpcCommand {
    Ping {
        id: Option<String>,
    },
    Status {
        id: Option<String>,
    },
    SendChat {
        #[serde(default)]
        id: Option<String>,
        target: String, // "channel" | "client" | "poke" | "server"
        target_id: Option<i32>,
        body: String,
    },
    JoinChannel {
        #[serde(default)]
        id: Option<String>,
        channel_id: Option<u64>,
        channel_name: Option<String>,
    },
    MoveClient {
        #[serde(default)]
        id: Option<String>,
        client_id: i32,
        channel_id: u64,
    },
    KickClient {
        #[serde(default)]
        id: Option<String>,
        client_id: i32,
        #[serde(default = "default_true")]
        from_server: bool,
        message: String,
    },
    BanClient {
        #[serde(default)]
        id: Option<String>,
        client_id: Option<i32>,
        uid: Option<String>,
        #[serde(default)]
        duration_seconds: u64,
        reason: String,
    },
    UnbanClient {
        #[serde(default)]
        id: Option<String>,
        ban_id: i64,
    },
    ListBans {
        #[serde(default)]
        id: Option<String>,
    },
    ModifyServerGroup {
        #[serde(default)]
        id: Option<String>,
        sgid: i64,
        #[serde(default)]
        client_db_id: i64,
        client_id: Option<i32>,
        add: bool,
    },
    ListClients {
        id: Option<String>,
    },
    ListChannels {
        id: Option<String>,
    },
    ListServerGroups {
        id: Option<String>,
    },
    SetAway {
        playing: bool,
    },
    SetHud {
        client_description: Option<String>,
        channel_id: Option<u64>,
        channel_topic: Option<String>,
        channel_description: Option<String>,
    },
    Play {
        track_id: String,
        source: String,
        #[serde(default)]
        seek_seconds: f64,
        audio_filter: Option<String>,
        max_seconds: Option<f64>,
        #[serde(default)]
        crossfade_ms: u32,
    },
    Stop,
    Pause,
    Resume,
    Seek {
        seconds: f64,
    },
    SetVolume {
        volume: f64,
    },
    SetDuck {
        active: bool,
        duck_volume: Option<f64>,
    },
    SetRxVoiceConfig {
        #[serde(default)]
        #[serde(skip_serializing_if = "Option::is_none")]
        id: Option<String>,
        sample_rate: u32,
    },
    FlushVoice,
    SetIcecast {
        url: Option<String>,
    },
    SetAudioTee {
        enabled: bool,
    },
    SetNickname {
        nickname: String,
    },
    SetWhisperTarget {
        #[serde(default)]
        channels: Vec<u64>,
        #[serde(default)]
        clients: Vec<i32>,
        #[serde(default)]
        server_group_id: Option<u64>,
        #[serde(default)]
        all_clients: bool,
    },
}

/// Control events sent from `moneypenny-media` (Rust) to `moneypenny-app` (Python).
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "event", rename_all = "snake_case")]
pub enum IpcEvent {
    Pong {
        id: Option<String>,
    },
    Hello {
        version: String,
        native_opus: bool,
        ts_connected: bool,
        ts_client_id: i32,
        ts_channel_id: u64,
    },
    Status {
        id: Option<String>,
        ts_connected: bool,
        ts_client_id: i32,
        ts_channel_id: u64,
        native_opus: bool,
        playback: serde_json::Value,
    },
    Clients {
        id: Option<String>,
        clients: Vec<ClientInfo>,
    },
    Channels {
        id: Option<String>,
        channels: Vec<ChannelInfo>,
    },
    ServerGroups {
        id: Option<String>,
        groups: Vec<ServerGroupInfo>,
    },
    AdminResult {
        id: Option<String>,
        ok: bool,
        message: String,
        #[serde(default)]
        ban_id: Option<i64>,
    },
    Bans {
        id: Option<String>,
        ok: bool,
        #[serde(default)]
        error: Option<String>,
        bans: Vec<BanInfo>,
    },
    TsConnected {
        #[serde(default)]
        ts_client_id: i32,
        #[serde(default)]
        ts_channel_id: u64,
    },
    TsDisconnected {
        reason: String,
    },
    TsChat {
        invoker_id: i32,
        invoker_uid: String,
        invoker_name: String,
        invoker_groups: Vec<String>,
        body: String,
    },
    TsPoke {
        invoker_id: i32,
        invoker_uid: String,
        invoker_name: String,
        invoker_groups: Vec<String>,
        body: String,
    },
    TsClientEnter {
        client_id: i32,
        nickname: String,
        #[serde(default)]
        channel_id: u64,
    },
    TsClientLeave {
        client_id: i32,
    },
    TsClientMoved {
        client_id: i32,
        target_channel_id: u64,
    },
    PlayerTrackStarted {
        track_id: String,
        source: String,
    },
    PlayerTrackEnded {
        track_id: String,
        reason: String,
    },
    PlayerTrackError {
        track_id: String,
        error: String,
    },
    Error {
        message: String,
    },
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ClientInfo {
    pub id: i32,
    #[serde(default)]
    pub database_id: i64,
    pub uid: String,
    pub nickname: String,
    pub channel_id: u64,
    pub client_type: u8,
    pub server_groups: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BanInfo {
    pub ban_id: i64,
    pub ip: String,
    pub name: String,
    pub uid: String,
    pub last_nickname: String,
    pub created: i64,
    pub duration: i64,
    pub invoker_name: String,
    pub reason: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ChannelInfo {
    pub id: u64,
    pub name: String,
    pub parent_id: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ServerGroupInfo {
    pub id: String,
    pub name: String,
}

pub async fn write_frame<W: AsyncWrite + Unpin>(
    writer: &mut W,
    frame: &IpcFrame,
) -> std::io::Result<()> {
    let (kind, payload): (u8, Vec<u8>) = match frame {
        IpcFrame::ControlJson(s) => (FRAME_CONTROL_JSON, s.as_bytes().to_vec()),
        IpcFrame::RxVoicePcm {
            speaker_id,
            dtx,
            sample_rate,
            is_whisper,
            pcm_16k,
        } => {
            let mut flags: u8 = 0;
            if *dtx {
                flags |= 0x01;
            }
            if *sample_rate == 24_000 {
                flags |= 0x02;
            }
            if *is_whisper {
                flags |= 0x04;
            }
            let mut p = Vec::with_capacity(5 + pcm_16k.len());
            p.extend_from_slice(&speaker_id.to_be_bytes());
            p.push(flags);
            p.extend_from_slice(pcm_16k);
            (FRAME_RX_VOICE_PCM, p)
        }
        IpcFrame::TxVoicePcm {
            utterance_id,
            channels,
            sample_rate,
            pcm,
        } => {
            let mut p = Vec::with_capacity(9 + pcm.len());
            p.extend_from_slice(&utterance_id.to_be_bytes());
            p.push(*channels);
            p.extend_from_slice(&sample_rate.to_be_bytes());
            p.extend_from_slice(pcm);
            (FRAME_TX_VOICE_PCM, p)
        }
        IpcFrame::TxVoiceEnd { utterance_id } => {
            (FRAME_TX_VOICE_END, utterance_id.to_be_bytes().to_vec())
        }
        IpcFrame::MixPcm { pcm_48k } => (FRAME_MIX_PCM, pcm_48k.clone()),
    };

    if payload.len() + 1 > MAX_FRAME_BYTES {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidInput,
            "IPC frame exceeds MAX_FRAME_BYTES",
        ));
    }
    let len = (payload.len() + 1) as u32;
    writer.write_all(&len.to_be_bytes()).await?;
    writer.write_all(&[kind]).await?;
    writer.write_all(&payload).await?;
    Ok(())
}

pub async fn read_frame<R: AsyncRead + Unpin>(
    reader: &mut R,
) -> std::io::Result<Option<IpcFrame>> {
    let mut len_buf = [0u8; 4];
    match reader.read_exact(&mut len_buf).await {
        Ok(_) => {}
        Err(e) if e.kind() == std::io::ErrorKind::UnexpectedEof => return Ok(None),
        Err(e) => return Err(e),
    }
    let len = u32::from_be_bytes(len_buf) as usize;
    if len == 0 || len > MAX_FRAME_BYTES {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidData,
            format!("invalid IPC frame length: {len}"),
        ));
    }
    let mut body = vec![0u8; len];
    reader.read_exact(&mut body).await?;
    let kind = body[0];
    let payload = &body[1..];

    match kind {
        FRAME_CONTROL_JSON => {
            let s = String::from_utf8(payload.to_vec()).map_err(|e| {
                std::io::Error::new(std::io::ErrorKind::InvalidData, format!("utf8: {e}"))
            })?;
            Ok(Some(IpcFrame::ControlJson(s)))
        }
        FRAME_RX_VOICE_PCM => {
            if payload.len() < 5 {
                return Err(std::io::Error::new(
                    std::io::ErrorKind::InvalidData,
                    "short RX voice frame",
                ));
            }
            let speaker_id = i32::from_be_bytes([payload[0], payload[1], payload[2], payload[3]]);
            let flags = payload[4];
            let dtx = flags & 0x01 != 0;
            let sample_rate = if flags & 0x02 != 0 { 24_000 } else { 16_000 };
            let is_whisper = flags & 0x04 != 0;
            Ok(Some(IpcFrame::RxVoicePcm {
                speaker_id,
                dtx,
                sample_rate,
                is_whisper,
                pcm_16k: payload[5..].to_vec(),
            }))
        }
        FRAME_TX_VOICE_PCM => {
            if payload.len() < 9 {
                return Err(std::io::Error::new(
                    std::io::ErrorKind::InvalidData,
                    "short TX voice frame",
                ));
            }
            let utterance_id = u32::from_be_bytes([payload[0], payload[1], payload[2], payload[3]]);
            let channels = payload[4];
            let sample_rate = u32::from_be_bytes([payload[5], payload[6], payload[7], payload[8]]);
            Ok(Some(IpcFrame::TxVoicePcm {
                utterance_id,
                channels,
                sample_rate,
                pcm: payload[9..].to_vec(),
            }))
        }
        FRAME_TX_VOICE_END => {
            if payload.len() != 4 {
                return Err(std::io::Error::new(
                    std::io::ErrorKind::InvalidData,
                    "invalid TX voice end frame",
                ));
            }
            let utterance_id = u32::from_be_bytes([payload[0], payload[1], payload[2], payload[3]]);
            Ok(Some(IpcFrame::TxVoiceEnd { utterance_id }))
        }
        FRAME_MIX_PCM => Ok(Some(IpcFrame::MixPcm {
            pcm_48k: payload.to_vec(),
        })),
        other => Err(std::io::Error::new(
            std::io::ErrorKind::InvalidData,
            format!("unknown IPC frame kind: {other}"),
        )),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::net::UnixStream;

    #[tokio::test]
    async fn uds_frame_roundtrip_all_types() {
        let (mut tx, mut rx) = UnixStream::pair().unwrap();

        let frames = vec![
            IpcFrame::ControlJson(serde_json::to_string(&IpcCommand::Pause).unwrap()),
            IpcFrame::RxVoicePcm {
                speaker_id: 42,
                dtx: false,
                sample_rate: 16_000,
                is_whisper: false,
                pcm_16k: vec![1, 2, 3, 4],
            },
            IpcFrame::TxVoicePcm {
                utterance_id: 99,
                channels: 1,
                sample_rate: 22_050,
                pcm: vec![10, 20, 30, 40],
            },
            IpcFrame::TxVoiceEnd { utterance_id: 99 },
            IpcFrame::MixPcm {
                pcm_48k: vec![5, 6, 7, 8],
            },
        ];

        for f in &frames {
            write_frame(&mut tx, f).await.unwrap();
        }
        tx.shutdown().await.unwrap();

        let mut received = Vec::new();
        while let Some(f) = read_frame(&mut rx).await.unwrap() {
            received.push(f);
        }
        assert_eq!(received, frames);
    }

    #[tokio::test]
    async fn rejects_oversized_frame_header() {
        let (mut tx, mut rx) = UnixStream::pair().unwrap();
        let huge = (MAX_FRAME_BYTES as u32) + 100;
        tx.write_all(&huge.to_be_bytes()).await.unwrap();
        let err = read_frame(&mut rx).await.unwrap_err();
        assert_eq!(err.kind(), std::io::ErrorKind::InvalidData);
    }

    #[tokio::test]
    async fn rx_voice_flags_roundtrip() {
        let (mut tx, mut rx) = UnixStream::pair().unwrap();
        for flags in [0x00u8, 0x01, 0x02, 0x07] {
            let speaker_id: i32 = 42;
            let raw_flags_payload = {
                let mut raw = Vec::new();
                raw.extend_from_slice(&speaker_id.to_be_bytes());
                raw.push(flags);
                raw.extend_from_slice(&[7, 8, 9, 10]);
                raw
            };
            tx.write_all(&((raw_flags_payload.len() + 1) as u32).to_be_bytes()).await.unwrap();
            tx.write_all(&[FRAME_RX_VOICE_PCM]).await.unwrap();
            tx.write_all(&raw_flags_payload).await.unwrap();
        }
        tx.shutdown().await.unwrap();
        let mut received = Vec::new();
        while let Some(f) = read_frame(&mut rx).await.unwrap() {
            received.push(f);
        }
        assert_eq!(received.len(), 4);
        for (flags, frame) in [0x00u8, 0x01, 0x02, 0x07].iter().zip(received.iter()) {
            match frame {
                IpcFrame::RxVoicePcm {
                    speaker_id,
                    dtx,
                    sample_rate,
                    is_whisper,
                    pcm_16k,
                } => {
                    assert_eq!(*speaker_id, 42);
                    assert_eq!(*dtx, flags & 0x01 != 0);
                    assert_eq!(*sample_rate, if flags & 0x02 != 0 { 24_000 } else { 16_000 });
                    assert_eq!(*is_whisper, flags & 0x04 != 0);
                    assert_eq!(pcm_16k, &vec![7, 8, 9, 10]);
                }
                other => panic!("unexpected {other:?}"),
            }
        }
    }

    #[tokio::test]
    async fn rx_voice_write_frame_emits_bitmask_flags() {
        let (mut tx, mut rx) = UnixStream::pair().unwrap();
        let frame = IpcFrame::RxVoicePcm {
            speaker_id: 7,
            dtx: true,
            sample_rate: 24_000,
            is_whisper: true,
            pcm_16k: vec![1, 2],
        };
        write_frame(&mut tx, &frame).await.unwrap();
        tx.shutdown().await.unwrap();
        let got = read_frame(&mut rx).await.unwrap().unwrap();
        match got {
            IpcFrame::RxVoicePcm { dtx, sample_rate, is_whisper, .. } => {
                assert!(dtx);
                assert_eq!(sample_rate, 24_000);
                assert!(is_whisper);
            }
            other => panic!("unexpected {other:?}"),
        }
    }

    #[test]
    fn set_rx_voice_config_json_shape() {
        let cmd = IpcCommand::SetRxVoiceConfig {
            id: None,
            sample_rate: 24_000,
        };
        let raw = serde_json::to_string(&cmd).unwrap();
        assert_eq!(raw, r#"{"cmd":"set_rx_voice_config","sample_rate":24000}"#);
        match serde_json::from_str::<IpcCommand>(&raw).unwrap() {
            IpcCommand::SetRxVoiceConfig { id, sample_rate } => {
                assert_eq!(id, None);
                assert_eq!(sample_rate, 24_000);
            }
            other => panic!("unexpected {other:?}"),
        }
    }

    #[test]
    fn nickname_and_whisper_commands_roundtrip_json() {
        let nick = IpcCommand::SetNickname {
            nickname: "Col. Penny".into(),
        };
        let raw_nick = serde_json::to_string(&nick).unwrap();
        match serde_json::from_str::<IpcCommand>(&raw_nick).unwrap() {
            IpcCommand::SetNickname { nickname } => assert_eq!(nickname, "Col. Penny"),
            other => panic!("unexpected {other:?}"),
        }

        let whisper = IpcCommand::SetWhisperTarget {
            channels: vec![10, 20],
            clients: vec![3],
            server_group_id: None,
            all_clients: false,
        };
        let raw_w = serde_json::to_string(&whisper).unwrap();
        match serde_json::from_str::<IpcCommand>(&raw_w).unwrap() {
            IpcCommand::SetWhisperTarget {
                channels,
                clients,
                server_group_id,
                all_clients,
            } => {
                assert_eq!(channels, vec![10, 20]);
                assert_eq!(clients, vec![3]);
                assert_eq!(server_group_id, None);
                assert!(!all_clients);
            }
            other => panic!("unexpected {other:?}"),
        }
    }
}
