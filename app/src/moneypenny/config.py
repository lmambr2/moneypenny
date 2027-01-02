"""Configuration contract for Moneypenny v2.

Strict security split:
- `Secrets` are read ONLY from process environment or systemd `CREDENTIALS_DIRECTORY`
  (`LoadCredential`). They are NEVER persisted in SQLite and NEVER serialized by HTTP APIs.
- `AppSettings` are typed, validated Pydantic v2 runtime settings stored atomically in the
  SQLite `settings` table with live hot-reload.
"""

from __future__ import annotations

import ipaddress
import os
import secrets
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from moneypenny.profiles import PROFILE_REGISTRY


def _read_secret(env_name: str, cred_name: str | None = None) -> str:
    """Read secret from systemd CREDENTIALS_DIRECTORY first, then environment."""
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY", "").strip()
    if cred_dir:
        fname = cred_name or env_name.lower()
        p = Path(cred_dir) / fname
        if p.is_file():
            return p.read_text(encoding="utf-8").strip()
    return os.environ.get(env_name, "").strip()


@dataclass(frozen=True, slots=True)
class Secrets:
    """Runtime secrets loaded solely from systemd LoadCredential / EnvironmentFile."""

    ts_server_password: str
    ts_webquery_api_key: str
    ts_identity: str
    llm_api_key: str
    uex_api_key: str
    tidal_token: str
    spotify_client_id: str
    spotify_client_secret: str
    mcp_token: str
    session_secret: str
    stt_api_key: str = ""
    tidal_refresh_token: str = ""

    @classmethod
    def from_env(cls, data_dir: Path | None = None) -> Secrets:
        session_secret = _read_secret("SESSION_SECRET", "session_secret")
        if not session_secret and data_dir is not None:
            keyfile = data_dir / ".session-secret"
            if keyfile.is_file():
                session_secret = keyfile.read_text(encoding="utf-8").strip()
            else:
                data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                if os.name == "posix":
                    os.chmod(data_dir, 0o700)
                session_secret = secrets.token_hex(32)
                fd = os.open(keyfile, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(session_secret)
                if os.name == "posix":
                    os.chmod(keyfile, 0o600)
        if not session_secret:
            session_secret = secrets.token_hex(32)

        return cls(
            ts_server_password=_read_secret("TS6_SERVER_PASSWORD"),
            ts_webquery_api_key=_read_secret("TS6_API_KEY"),
            ts_identity=_read_secret("TS_IDENTITY"),
            llm_api_key=_read_secret("LLM_API_KEY"),
            uex_api_key=_read_secret("UEX_API_KEY"),
            tidal_token=_read_secret("TIDAL_TOKEN"),
            spotify_client_id=_read_secret("SPOTIFY_CLIENT_ID"),
            spotify_client_secret=_read_secret("SPOTIFY_CLIENT_SECRET"),
            mcp_token=_read_secret("MCP_TOKEN"),
            session_secret=session_secret,
            stt_api_key=_read_secret("STT_API_KEY"),
            tidal_refresh_token=_read_secret("TIDAL_REFRESH_TOKEN"),
        )

    def status_summary(self) -> dict[str, bool]:
        """Safe boolean presence flags for diagnostics UI — never exposes values."""
        return {
            "ts_server_password": bool(self.ts_server_password),
            "ts_webquery_api_key": bool(self.ts_webquery_api_key),
            "ts_identity": bool(self.ts_identity),
            "llm_api_key": bool(self.llm_api_key),
            "uex_api_key": bool(self.uex_api_key),
            "tidal_token": bool(self.tidal_token or self.tidal_refresh_token),
            "spotify_credentials": bool(self.spotify_client_id and self.spotify_client_secret),
            "mcp_token": bool(self.mcp_token),
            "session_secret": bool(self.session_secret),
            "stt_api_key": bool(self.stt_api_key),
        }


class LlmSettings(BaseModel):
    enabled: bool = True
    backend: Literal["auto", "ollama", "llama_server"] = "auto"
    primary_url: str = "http://127.0.0.1:11434/v1"
    primary_model: str = "hf.co/unsloth/gemma-4-12B-it-qat-GGUF:UD-Q4_K_XL"
    fallback_url: str = ""
    fallback_model: str = ""
    analyst_enabled: bool = False
    analyst_url: str = "http://127.0.0.1:11434/v1"
    analyst_model: str = "gemma-4-31b-it"
    vision_url: str = ""
    vision_model: str = ""
    embedding_url: str = "http://127.0.0.1:8081/v1"
    embedding_model: str = "Qwen3-Embedding-0.6B-Q8_0"
    # Prepended to search queries only. Empty stores and searches raw text.
    embedding_query_prefix: str = (
        "Instruct: Given a query, retrieve relevant memories, commands, or game knowledge\nQuery: "
    )
    rerank_url: str = "http://127.0.0.1:8082/v1"  # empty disables the cross-encoder
    rerank_model: str = "Qwen3-Reranker-0.6B-Q8_0"
    cache_prompt: bool = True
    enable_tool_calling: bool = True
    temperature: float = Field(default=0.4, ge=0.0, le=2.0)
    max_tokens: int = Field(default=4096, ge=64, le=65536)
    analyst_max_tokens: int = Field(default=16384, ge=256, le=65536)
    num_ctx: int = Field(default=65536, ge=2048, le=262144)
    history_ttl_hours: float = Field(default=4.0, ge=0.25, le=72.0)
    persona_prompt: str = (
        "You are Colonel Moneypenny, a sharp, composed British operations officer and radio DJ. "
        "Write the way you speak: short sentences, quite, right, whilst. No American filler. "
        "Be concise and accurate. Cite doctrine sources when answering from the knowledge base. "
        "Music you put on plays for the channel. You do not hear it."
    )


class RagSettings(BaseModel):
    enabled: bool = True
    top_k: int = Field(default=6, ge=1, le=25)
    chunk_max_chars: int = Field(default=1200, ge=200, le=4000)
    rrf_k: int = Field(default=60, ge=1, le=200)
    auto_watch_file_drop: bool = True
    default_classification: str = "unclassified"


class VoiceSettings(BaseModel):
    mode: Literal["off", "cascaded"] = "cascaded"
    wake_words: list[str] = Field(default_factory=lambda: ["moneypenny", "penny", "colonel"])
    whisper_url: str = "http://127.0.0.1:9000"
    whisper_model: str = ""
    piper_model_path: str = "/opt/moneypenny/models/piper/en_GB-cori-medium.onnx"
    # Empty skips the resident server and uses Piper only.
    tts_url: str = "http://127.0.0.1:8804"
    silero_vad_path: str = "/opt/moneypenny/models/silero/silero_vad.onnx"

    @field_validator("mode", mode="before")
    @classmethod
    def _retired_duplex_mode(cls, value: object) -> object:
        # Saved rows from the retired S2S path stay loadable and run cascaded.
        if value == "duplex":
            return "cascaded"
        return value

    # Empty disables the CPU keyword spotter. A directory holding the sherpa-onnx
    # zipformer gigaspeech KWS model (tokens, bpe, int8 encoder and joiner).
    kws_model_dir: str = ""
    vad_threshold: float = Field(default=0.5, ge=0.05, le=0.95)
    silence_ms: int = Field(default=650, ge=200, le=3000)
    max_utterance_sec: float = Field(default=45.0, ge=5.0, le=180.0)
    duck_volume: float = Field(default=15.0, ge=0.0, le=100.0)
    reply_in_voice: bool = True
    stream_tts: bool = True
    user_aliases: dict[str, str] = Field(default_factory=dict)


class MusicSettings(BaseModel):
    blocked_genres: list[str] = Field(
        default_factory=lambda: ["rap", "hip hop", "r&b", "trap", "drill", "reggaeton"]
    )
    loudnorm: bool = True
    crossfade_ms: int = Field(default=2000, ge=0, le=5000)
    allow_lan_streams: bool = False
    allowed_stream_hosts: list[str] = Field(default_factory=list)
    save_youtube_to_library: bool = False
    tidal_bridge_url: str = ""
    tidal_quality: Literal["LOW", "HIGH", "LOSSLESS", "HI_RES_LOSSLESS"] = "LOSSLESS"


class RadioProfile(BaseModel):
    genre_filter: list[str] = Field(default_factory=list)
    mood_filter: list[str] = Field(default_factory=list)
    bpm_min: float | None = Field(default=None, ge=30.0, le=300.0)
    bpm_max: float | None = Field(default=None, ge=30.0, le=300.0)
    bumper_topics: list[str] = Field(default_factory=list)


def _default_radio_profiles() -> dict[str, RadioProfile]:
    return {
        "ops": RadioProfile(
            genre_filter=["synthwave", "soundtrack", "electronic", "orchestral"],
            mood_filter=["focused", "tactical", "driving"],
            bpm_min=95.0,
            bpm_max=135.0,
            bumper_topics=["active operations", "logistics readiness", "fleet coordination"],
        ),
        "mining": RadioProfile(
            genre_filter=["ambient", "synthwave", "space", "chill"],
            mood_filter=["steady", "relaxed", "industrial"],
            bpm_min=75.0,
            bpm_max=115.0,
            bumper_topics=["refinery yield tips", "ore prices", "cargo runs"],
        ),
        "combat": RadioProfile(
            genre_filter=["metal", "rock", "darksynth", "industrial"],
            mood_filter=["intense", "aggressive", "high-energy"],
            bpm_min=120.0,
            bpm_max=180.0,
            bumper_topics=["weapons hot", "wing cohesion", "shields and flares"],
        ),
        "chill": RadioProfile(
            genre_filter=["lofi", "ambient", "jazz", "downtempo"],
            mood_filter=["calm", "late-night", "relaxed"],
            bpm_min=60.0,
            bpm_max=100.0,
            bumper_topics=["hangar banter", "station weather", "next jump window"],
        ),
    }


class RadioSettings(BaseModel):
    enabled: bool = False
    dead_air_fill: bool = True
    bumper_every_n_tracks: int = Field(default=3, ge=1, le=20)
    harmonic_mixing: bool = True
    min_artist_repeat_tracks: int = Field(default=4, ge=0, le=50)
    station_name: str = "Moneypenny Ops Radio"
    icecast_url: str = ""
    genre_filter: list[str] = Field(default_factory=list)
    mood_filter: list[str] = Field(default_factory=list)
    bpm_min: float | None = Field(default=None, ge=30.0, le=300.0)
    bpm_max: float | None = Field(default=None, ge=30.0, le=300.0)
    bumper_topics: list[str] = Field(default_factory=list)
    llm_bumpers: bool = True
    active_profile: str = ""
    profiles: dict[str, RadioProfile] = Field(default_factory=_default_radio_profiles)
    empty_channel_stop_sec: int = Field(default=10, ge=-1, le=3600)
    youtube_seed_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    youtube_seed_queries: list[str] = Field(default_factory=list)


class HudSettings(BaseModel):
    enabled: bool = True
    update_client_description: bool = True
    announce_now_playing: bool = True
    hud_channel_id: int = Field(default=0, ge=0)
    min_interval_sec: float = Field(default=10.0, ge=2.0, le=300.0)


class RightsRule(BaseModel):
    min_role: Literal["guest", "member", "dj", "analyst", "admin"] = "member"
    allowed_uids: list[str] = Field(default_factory=list)
    allowed_server_groups: list[str] = Field(default_factory=list)


class RightsSettings(BaseModel):
    default_deny: bool = True
    admin_uids: list[str] = Field(default_factory=list)
    admin_server_groups: list[str] = Field(default_factory=lambda: ["6"])
    analyst_server_groups: list[str] = Field(default_factory=list)
    dj_server_groups: list[str] = Field(default_factory=lambda: ["7"])
    member_server_groups: list[str] = Field(default_factory=lambda: ["7"])
    classification_groups: dict[str, list[str]] = Field(
        default_factory=lambda: {
            "unclassified": [],
            "org": ["7", "6"],
            "restricted": ["6"],
            "classified": ["6"],
        }
    )
    command_overrides: dict[str, RightsRule] = Field(default_factory=dict)


class EconomySettings(BaseModel):
    enabled: bool = True
    uex_base_url: str = "https://api.uexcorp.space/2.0"
    sc_trade_base_url: str = "https://sc-trade.tools/api"
    sc_wiki_base_url: str = "https://api.star-citizen.wiki/api/v2"
    cache_ttl_minutes: int = Field(default=60, ge=5, le=1440)
    ship_list_filename: str = "Ship_List.md"
    patch_diff_interval_hours: float = Field(default=24.0, ge=0.0, le=720.0)


class RoastSettings(BaseModel):
    enabled: bool = True
    capture_quotes: bool = True
    max_quotes_per_user: int = Field(default=100, ge=10, le=1000)
    style_prompt: str = (
        "Deliver a sharp, dry, 2-sentence military-officer roast referencing one of "
        "their actual TeamSpeak quotes below."
    )


class McpSettings(BaseModel):
    enabled: bool = False
    require_confirmation_for_high_impact: bool = True


class ValheimSettings(BaseModel):
    server_dir: str = ""
    strata_url: str = ""
    strata_model: str = ""


def profile_vision_routes() -> dict[str, tuple[str, ...]]:
    """Vision route labels owned by each built-in domain pack."""
    return {name: tuple(profile.vision_routes) for name, profile in PROFILE_REGISTRY.items()}


BUILTIN_PROFILES: tuple[str, ...] = tuple(PROFILE_REGISTRY)


def classify_active_profiles(
    active_profiles: list[str],
    *,
    vision_routes_by_profile: dict[str, tuple[str, ...] | list[str]] | None = None,
) -> tuple[list[str], str | None]:
    """Return the cleaned profile list and a rejection reason, or None when it is valid.

    The reason is built from the submitted names so a caller can show it without
    forwarding an exception object.
    """
    routes_map = vision_routes_by_profile if vision_routes_by_profile is not None else profile_vision_routes()
    cleaned = [str(p).strip() for p in active_profiles if str(p).strip()]
    unknown = [p for p in cleaned if p not in routes_map]
    if unknown:
        return cleaned, f"Unknown profile(s): {', '.join(unknown)}"

    seen_profiles: set[str] = set()
    route_owners: dict[str, str] = {}
    for prof in cleaned:
        if prof in seen_profiles:
            return cleaned, f"Duplicate active profile: {prof}"
        seen_profiles.add(prof)
        for route in routes_map[prof]:
            if route in route_owners:
                return (
                    cleaned,
                    f"Duplicate OCR vision route '{route}' across profiles '{route_owners[route]}' and '{prof}'",
                )
            route_owners[route] = prof
    return cleaned, None


def validate_active_profiles(
    active_profiles: list[str],
    *,
    vision_routes_by_profile: dict[str, tuple[str, ...] | list[str]] | None = None,
) -> list[str]:
    """Validate selected domain profiles and reject unknown names or duplicate OCR vision routes."""
    cleaned, reason = classify_active_profiles(
        active_profiles, vision_routes_by_profile=vision_routes_by_profile
    )
    if reason is not None:
        raise ValueError(reason)
    return cleaned


def npu_hub_url_allowed(url: str) -> bool:
    """True only for loopback/private addresses the NPU hub may run on (no DNS resolution).

    Allowed: http/https URLs whose host is `localhost`, a literal IPv4 in
    127.0.0.0/8, 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 or 100.64.0.0/10,
    or the literal IPv6 `::1`. Link-local (169.254.0.0/16) and fe80::/10 are
    rejected even though Python marks them private.
    """
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = parsed.hostname
    if not host:
        return False
    if host.casefold() == "localhost":
        return True
    try:
        ipv4 = ipaddress.IPv4Address(host)
    except ValueError:
        try:
            ipv6 = ipaddress.IPv6Address(host)
        except ValueError:
            return False  # non-IP hostnames are rejected
        else:
            return ipv6 == ipaddress.IPv6Address("::1")
    allowed_v4 = (
        ipaddress.IPv4Network("127.0.0.0/8"),
        ipaddress.IPv4Network("10.0.0.0/8"),
        ipaddress.IPv4Network("172.16.0.0/12"),
        ipaddress.IPv4Network("192.168.0.0/16"),
        ipaddress.IPv4Network("100.64.0.0/10"),
    )
    return any(ipv4 in net for net in allowed_v4)


class AppSettings(BaseModel):
    bot_nickname: str = "Moneypenny"
    default_volume: float = Field(default=50.0, ge=0.0, le=100.0)
    auto_follow: bool = True
    idle_channel: str = ""
    runtime_tier: Literal["solo_legacy", "hybrid_npu", "org_full"] = "solo_legacy"
    active_profiles: list[str] = Field(default_factory=lambda: ["star_citizen"])
    npu_enabled: bool = False
    npu_hub_url: str = "http://127.0.0.1:18095"
    npu_timeout_s: float = Field(default=5.0, gt=0.0, le=60.0)
    vision_triage_enabled: bool = False
    music_radio_enabled: bool = True
    vision_min_confidence: float = Field(default=0.55, ge=0.0, le=1.0)
    vision_vlm_model: str = ""
    music: MusicSettings = Field(default_factory=MusicSettings)
    llm: LlmSettings = Field(default_factory=LlmSettings)
    rag: RagSettings = Field(default_factory=RagSettings)
    voice: VoiceSettings = Field(default_factory=VoiceSettings)
    radio: RadioSettings = Field(default_factory=RadioSettings)
    hud: HudSettings = Field(default_factory=HudSettings)
    rights: RightsSettings = Field(default_factory=RightsSettings)
    economy: EconomySettings = Field(default_factory=EconomySettings)
    roast: RoastSettings = Field(default_factory=RoastSettings)
    mcp: McpSettings = Field(default_factory=McpSettings)
    valheim: ValheimSettings = Field(default_factory=ValheimSettings)

    @field_validator("active_profiles")
    @classmethod
    def _validate_profiles(cls, value: list[str]) -> list[str]:
        return validate_active_profiles(value)

    @field_validator("npu_hub_url")
    @classmethod
    def _validate_npu_hub_url(cls, value: str) -> str:
        if not npu_hub_url_allowed(value):
            raise ValueError("npu_hub_url is not a loopback or private address")
        return value



@dataclass(frozen=True, slots=True)
class RuntimePaths:
    data_dir: Path
    db_path: Path
    music_dir: Path
    doctrine_dir: Path
    exports_dir: Path
    ts_files_dir: Path | None
    media_socket: Path
    skills_dir: Path | None = None

    @property
    def effective_skills_dir(self) -> Path:
        return self.skills_dir if self.skills_dir is not None else (self.data_dir / "skills")

    @classmethod
    def from_env(cls) -> RuntimePaths:
        data_dir = Path(os.environ.get("DATA_DIR", "./data")).resolve()
        music_dir = Path(os.environ.get("MUSIC_DIR", "./music")).resolve()
        doctrine_dir = Path(os.environ.get("DOCTRINE_DIR", str(data_dir / "doctrine"))).resolve()
        exports_dir = Path(os.environ.get("EXPORTS_DIR", str(data_dir / "exports"))).resolve()
        skills_dir = Path(os.environ.get("SKILLS_DIR", str(data_dir / "skills"))).resolve()
        ts_files_raw = os.environ.get("TS6_FILES_DIR", "").strip()
        ts_files_dir = Path(ts_files_raw).resolve() if ts_files_raw else None
        import tempfile

        runtime_dir = os.environ.get("XDG_RUNTIME_DIR", tempfile.gettempdir())
        default_sock = str(Path(runtime_dir) / "moneypenny" / "media.sock")
        media_socket = Path(os.environ.get("MEDIA_SOCKET_PATH", default_sock))
        return cls(
            data_dir=data_dir,
            db_path=data_dir / "moneypenny.db",
            music_dir=music_dir,
            doctrine_dir=doctrine_dir,
            exports_dir=exports_dir,
            ts_files_dir=ts_files_dir,
            media_socket=media_socket,
            skills_dir=skills_dir,
        )
