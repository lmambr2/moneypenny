// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Real-time audio subsystem: libopus encode/decode, per-speaker RX decoder pool,
//! PCM helpers/resamplers, and the 2-bus 48 kHz stereo PCM mixer.

pub mod mixer;
pub mod opus_packet;
pub mod pcm;

#[cfg(feature = "opus")]
pub mod codec;
#[cfg(feature = "opus")]
pub mod rx_pool;

use thiserror::Error;

#[derive(Debug, Error)]
pub enum AudioError {
    #[error("odd PCM byte length")]
    OddPcmLength,
    #[error("non-finite gain")]
    NonFiniteGain,
    #[error("unsupported channels: {0}")]
    Channels(u32),
    #[error("unsupported sample rate: {0}")]
    SampleRate(u32),
    #[error("opus error: {0}")]
    Opus(String),
}

pub type Result<T> = std::result::Result<T, AudioError>;

pub const SAMPLE_RATE: u32 = 48_000;
pub const CHANNELS: u32 = 2;
pub const FRAME_DURATION_MS: u64 = 20;
pub const FRAME_SAMPLES_PER_CH: usize = (SAMPLE_RATE as usize * FRAME_DURATION_MS as usize) / 1000; // 960
pub const FRAME_SAMPLES_STEREO: usize = FRAME_SAMPLES_PER_CH * CHANNELS as usize; // 1920
pub const PCM_FRAME_BYTES: usize = FRAME_SAMPLES_STEREO * 2; // 3840

pub fn native_opus_available() -> bool {
    cfg!(feature = "opus")
}
