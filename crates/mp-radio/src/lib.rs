// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Director, clock, bumpers (rewrite Phase 7). `docs/radio.md`.
//! Disabled radio is byte-identical to play_next(). TTS is never between skip and music.

mod analyzer;
mod bumper_cache;
mod bumpers;
mod clock;
mod director;
mod harmonic;
mod icecast;
mod prerecorded;
mod relay;
mod rotation;
mod runtime;
mod seed;
mod time_check;

pub use analyzer::{
    AnalyzedTrack, analyze_audio_file, analyzer_available, aubio_available, keyfinder_available,
    parse_aubio_bpm, parse_keyfinder_output,
};
pub use bumper_cache::BumperCache;
pub use bumpers::PrewarmTally;
pub use clock::{FormatClock, is_within_quiet_hours, parse_hhmm};
pub use director::{Boundary, BuiltBumper, CueResult, RadioDirector, RadioStatus};
pub use harmonic::{HarmonicMeta, camelot_compatible, order_keys_harmonically, to_camelot};
pub use icecast::{
    IcecastStatus, IcecastTee, build_icecast_ffmpeg_args, redact_icecast_url, validate_icecast_url,
};
pub use mp_config::{RadioConfig, RadioProfile};
pub use prerecorded::{PrerecordedPool, default_bumper_dir};
pub use relay::{RelayScheduler, RelaySpec, RelayStatus, resolve_relay_from_profile};
pub use rotation::{
    RotationMeta, SeparationPolicy, SmartTrackMeta, order_by_energy_continuity,
    order_keys_with_separation, order_smart_rotation,
};
pub use runtime::{RadioRuntime, RadioStatusSnapshot};
pub use seed::{LocalSeedPlan, program_station, seed_local_tracks, seed_with_plan};
