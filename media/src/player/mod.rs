// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Media playback engine: ffmpeg Bus A decoding, SSRF URL guard, path containment,
//! and optional Icecast PCM tee.

pub mod engine;
pub mod ffmpeg;
pub mod url_guard;

pub use engine::{MediaEngine, PlaybackSnapshot, PlayerEvent};
