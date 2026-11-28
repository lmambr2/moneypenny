// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! OpenAI-compatible `/v1/audio/speech` (Piper). Whisper/Piper stay out of process.

use std::time::Duration;

use serde_json::json;

use crate::speak::{text_to_spoken, tts_timeout_for_text};

#[derive(Clone)]
pub struct HttpTtsClient {
    url: String,
    voice: String,
    model: String,
    format: String,
    timeout: Duration,
    http: reqwest::Client,
}

impl HttpTtsClient {
    pub fn new(url: impl Into<String>, voice: impl Into<String>) -> Self {
        let url = url.into().trim_end_matches('/').to_string();
        let timeout = Duration::from_secs(20);
        let http = reqwest::Client::builder()
            .timeout(Duration::from_secs(120))
            .build()
            .expect("reqwest");
        Self {
            url,
            voice: {
                let v = voice.into();
                if v.is_empty() {
                    "en_GB-cori-medium".into()
                } else {
                    v
                }
            },
            model: "piper".into(),
            format: "wav".into(),
            timeout,
            http,
        }
    }

    pub async fn synthesize(&self, text: &str) -> Result<(Vec<u8>, String), String> {
        let spoken = text_to_spoken(text);
        if spoken.is_empty() {
            return Ok((Vec::new(), self.format.clone()));
        }
        let timeout = Duration::from_millis(tts_timeout_for_text(
            &spoken,
            self.timeout.as_millis() as u64,
            120_000,
        ));
        let url = format!("{}/v1/audio/speech", self.url);
        let res = self
            .http
            .post(&url)
            .timeout(timeout)
            .header("content-type", "application/json")
            .json(&json!({
                "model": self.model,
                "input": spoken,
                "voice": self.voice,
                "response_format": self.format,
            }))
            .send()
            .await
            .map_err(|e| e.to_string())?;
        if !res.status().is_success() {
            return Err(format!("tts http {}", res.status()));
        }
        let audio = res.bytes().await.map_err(|e| e.to_string())?.to_vec();
        Ok((audio, self.format.clone()))
    }
}

struct ParsedWav<'a> {
    fmt: &'a [u8],
    data: &'a [u8],
}

fn parse_wav(bytes: &[u8]) -> Option<ParsedWav<'_>> {
    if bytes.len() < 12 || &bytes[0..4] != b"RIFF" || &bytes[8..12] != b"WAVE" {
        return None;
    }
    let mut off = 12usize;
    let mut fmt: Option<&[u8]> = None;
    let mut data: Option<&[u8]> = None;
    while off + 8 <= bytes.len() {
        let id = &bytes[off..off + 4];
        let size = u32::from_le_bytes(bytes[off + 4..off + 8].try_into().ok()?) as usize;
        let payload_start = off + 8;
        let payload_end = payload_start.checked_add(size)?.min(bytes.len());
        let payload = &bytes[payload_start..payload_end];
        if id == b"fmt " {
            fmt = Some(payload);
        } else if id == b"data" {
            data = Some(payload);
        }
        // Chunks are 2-byte aligned in RIFF.
        off = payload_start.checked_add(size + (size & 1))?;
    }
    Some(ParsedWav {
        fmt: fmt?,
        data: data?,
    })
}

/// Concatenate multiple RIFF/WAVE PCM clips into a single valid WAV file with
/// one RIFF header and combined `data` chunk. Clips with mismatched formats are
/// skipped; non-WAV inputs fall back to the first non-empty clip.
pub fn merge_wav_clips(clips: &[Vec<u8>]) -> Vec<u8> {
    let non_empty: Vec<&Vec<u8>> = clips.iter().filter(|c| !c.is_empty()).collect();
    if non_empty.is_empty() {
        return Vec::new();
    }
    if non_empty.len() == 1 {
        return non_empty[0].clone();
    }
    let Some(first) = parse_wav(non_empty[0]) else {
        return non_empty[0].clone();
    };
    let mut pcm = Vec::new();
    pcm.extend_from_slice(first.data);
    for clip in &non_empty[1..] {
        if let Some(parsed) = parse_wav(clip) {
            // Compare audio format + channels + sample rate + bits per sample (first 16 bytes of fmt).
            let same_fmt = first.fmt.len() >= 16
                && parsed.fmt.len() >= 16
                && first.fmt[..16] == parsed.fmt[..16];
            if same_fmt {
                pcm.extend_from_slice(parsed.data);
            }
        }
    }
    let fmt_len = first.fmt.len();
    let fmt_pad = fmt_len & 1;
    let data_len = pcm.len();
    let data_pad = data_len & 1;
    let riff_size = (4 + 8 + fmt_len + fmt_pad + 8 + data_len + data_pad) as u32;
    let mut out = Vec::with_capacity(8 + riff_size as usize);
    out.extend_from_slice(b"RIFF");
    out.extend_from_slice(&riff_size.to_le_bytes());
    out.extend_from_slice(b"WAVE");
    out.extend_from_slice(b"fmt ");
    out.extend_from_slice(&(fmt_len as u32).to_le_bytes());
    out.extend_from_slice(first.fmt);
    if fmt_pad == 1 {
        out.push(0);
    }
    out.extend_from_slice(b"data");
    out.extend_from_slice(&(data_len as u32).to_le_bytes());
    out.extend_from_slice(&pcm);
    if data_pad == 1 {
        out.push(0);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn make_wav(pcm: &[u8], sample_rate: u32) -> Vec<u8> {
        let mut out = Vec::new();
        let data_len = pcm.len() as u32;
        let riff_size = 36 + data_len;
        let byte_rate = sample_rate * 2;
        out.extend_from_slice(b"RIFF");
        out.extend_from_slice(&riff_size.to_le_bytes());
        out.extend_from_slice(b"WAVE");
        out.extend_from_slice(b"fmt ");
        out.extend_from_slice(&16u32.to_le_bytes());
        out.extend_from_slice(&1u16.to_le_bytes()); // PCM
        out.extend_from_slice(&1u16.to_le_bytes()); // mono
        out.extend_from_slice(&sample_rate.to_le_bytes());
        out.extend_from_slice(&byte_rate.to_le_bytes());
        out.extend_from_slice(&2u16.to_le_bytes()); // block align
        out.extend_from_slice(&16u16.to_le_bytes()); // bits
        out.extend_from_slice(b"data");
        out.extend_from_slice(&data_len.to_le_bytes());
        out.extend_from_slice(pcm);
        out
    }

    #[test]
    fn merge_wav_clips_produces_single_valid_riff_header() {
        let a = make_wav(&[1, 2, 3, 4], 22_050);
        let b = make_wav(&[5, 6, 7, 8, 9, 10], 22_050);
        let merged = merge_wav_clips(&[a, b]);
        assert_eq!(&merged[0..4], b"RIFF");
        assert_eq!(&merged[8..12], b"WAVE");
        let parsed = parse_wav(&merged).expect("valid merged wav");
        assert_eq!(parsed.data, &[1, 2, 3, 4, 5, 6, 7, 8, 9, 10]);
        let riff_size = u32::from_le_bytes(merged[4..8].try_into().unwrap()) as usize;
        assert_eq!(riff_size + 8, merged.len());
    }
}
