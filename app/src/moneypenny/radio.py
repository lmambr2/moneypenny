"""Autonomous Radio Director: Camelot harmonic rotation, format clock, and live bumpers."""

from __future__ import annotations

import random
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

from moneypenny.config import RadioSettings
from moneypenny.db.store import Database
from moneypenny.music import LocalLibrary, MusicController, Track

# Camelot wheel mapping for harmonic transitions (key_name -> (number 1..12, letter 'A'|'B'))
_CAMELOT: dict[str, tuple[int, str]] = {
    "ab minor": (1, "A"),
    "g# minor": (1, "A"),
    "b major": (1, "B"),
    "eb minor": (2, "A"),
    "d# minor": (2, "A"),
    "f# major": (2, "B"),
    "gb major": (2, "B"),
    "bb minor": (3, "A"),
    "a# minor": (3, "A"),
    "db major": (3, "B"),
    "c# major": (3, "B"),
    "f minor": (4, "A"),
    "ab major": (4, "B"),
    "g# major": (4, "B"),
    "c minor": (5, "A"),
    "eb major": (5, "B"),
    "d# major": (5, "B"),
    "g minor": (6, "A"),
    "bb major": (6, "B"),
    "a# major": (6, "B"),
    "d minor": (7, "A"),
    "f major": (7, "B"),
    "a minor": (8, "A"),
    "c major": (8, "B"),
    "e minor": (9, "A"),
    "g major": (9, "B"),
    "b minor": (10, "A"),
    "d major": (10, "B"),
    "f# minor": (11, "A"),
    "gb minor": (11, "A"),
    "a major": (11, "B"),
    "c# minor": (12, "A"),
    "db minor": (12, "A"),
    "e major": (12, "B"),
}


def to_camelot(musical_key: str | None, scale: str | None = None) -> tuple[int, str] | None:
    if not musical_key:
        return None
    k = musical_key.strip().lower()
    if len(k) >= 2 and k[-1] in ("a", "b") and k[:-1].isdigit():
        num = int(k[:-1])
        if 1 <= num <= 12:
            return num, k[-1].upper()
    combined = f"{k} {(scale or 'major').strip().lower()}".strip()
    return _CAMELOT.get(combined) or _CAMELOT.get(k)


def harmonic_compatibility(cur_key: tuple[int, str] | None, cand_key: tuple[int, str] | None) -> float:
    """Return 1.0 for exact/adjacent Camelot wheel match, 0.4 for energy boost, 0.0 otherwise."""
    if not cur_key or not cand_key:
        return 0.0
    n1, m1 = cur_key
    n2, m2 = cand_key
    if n1 == n2 and m1 == m2:
        return 1.0
    if n1 == n2 and m1 != m2:
        return 0.9  # relative major/minor
    dist = min((n2 - n1) % 12, (n1 - n2) % 12)
    if m1 == m2 and dist == 1:
        return 1.0  # +/- 1 step on Camelot wheel
    if m1 == m2 and dist == 2:
        return 0.4  # energy boost
    return 0.0


class RadioDirector:
    """Format clock + smart/harmonic rotation + Bus B/jingle bumper announcer."""

    def __init__(
        self,
        db: Database,
        library: LocalLibrary,
        music: MusicController,
        settings: RadioSettings,
        speak_callback: Any | None = None,
        llm: Any | None = None,
        external_resolver: Callable[[str], Awaitable[Track | None]] | None = None,
    ) -> None:
        self.db = db
        self.library = library
        self.music = music
        self.settings = settings
        self.speak_callback = speak_callback
        self.llm = llm
        self.external_resolver = external_resolver
        self.enabled: bool = settings.enabled
        self.tracks_since_bumper: int = 0
        self._recent_keys: deque[str] = deque(maxlen=25)
        self._recent_artists: deque[str] = deque(maxlen=max(1, settings.min_artist_repeat_tracks))
        self._last_camelot: tuple[int, str] | None = None

    def _bumper_pool(self) -> list[Track]:
        tags_by_key = {row["track_key"]: row for row in self.db.list_all_track_tags()}
        return [
            t
            for t in self.library.tracks
            if not self.db.is_blacklisted(t.track_key) and bool((tags_by_key.get(t.track_key) or {}).get("bumper"))
        ]

    def pick_audio_bumper(self) -> Track | None:
        pool = self._bumper_pool()
        return random.choice(pool) if pool else None

    def apply_profile(self, name: str) -> bool:
        key = name.strip().lower()
        if key in ("off", "clear", "none", ""):
            self.settings.active_profile = ""
            self.settings.genre_filter = []
            self.settings.mood_filter = []
            self.settings.bpm_min = None
            self.settings.bpm_max = None
            self.settings.bumper_topics = []
            return True
        profile = self.settings.profiles.get(key)
        if profile is None:
            return False
        self.settings.active_profile = key
        self.settings.genre_filter = list(profile.genre_filter)
        self.settings.mood_filter = list(profile.mood_filter)
        self.settings.bpm_min = profile.bpm_min
        self.settings.bpm_max = profile.bpm_max
        self.settings.bumper_topics = list(profile.bumper_topics)
        return True

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "station_name": self.settings.station_name,
            "active_profile": self.settings.active_profile,
            "harmonic_mixing": self.settings.harmonic_mixing,
            "bumper_every_n_tracks": self.settings.bumper_every_n_tracks,
            "tracks_since_bumper": self.tracks_since_bumper,
            "bumper_tracks": len(self._bumper_pool()),
            "empty_channel_stop_sec": self.settings.empty_channel_stop_sec,
            "icecast_url": self.settings.icecast_url,
            "library_count": len(self.library.tracks),
        }

    def pick_next_track(self) -> Track | None:
        pool = [
            t
            for t in self.library.tracks
            if not self.db.is_blacklisted(t.track_key) and self.music.check_genre_allowed(t)[0]
        ]
        if not pool:
            return None

        tags_by_key = {row["track_key"]: row for row in self.db.list_all_track_tags()}
        scored: list[tuple[float, Track]] = []
        recent_artists = {a.lower() for a in self._recent_artists if a}
        want_genres = {g.strip().lower() for g in self.settings.genre_filter if g.strip()}
        want_moods = {m.strip().lower() for m in self.settings.mood_filter if m.strip()}
        bpm_min = self.settings.bpm_min
        bpm_max = self.settings.bpm_max
        has_filters = bool(want_genres or want_moods or bpm_min is not None or bpm_max is not None)

        def _matches_filters(tags: dict[str, Any]) -> bool:
            if want_genres:
                g_hay = f"{tags.get('genre') or ''} {tags.get('subgenre') or ''}".lower()
                if not any(g in g_hay for g in want_genres):
                    return False
            if want_moods:
                m_hay = str(tags.get("mood") or "").lower()
                if not any(m in m_hay for m in want_moods):
                    return False
            bpm = tags.get("bpm")
            if bpm_min is not None and (bpm is None or float(bpm) < bpm_min):
                return False
            return not (bpm_max is not None and (bpm is None or float(bpm) > bpm_max))

        for track in pool:
            tags = tags_by_key.get(track.track_key) or {}
            if tags.get("bumper"):
                continue  # bumpers are scheduled separately by the format clock
            if has_filters and not _matches_filters(tags):
                continue
            score = 1.0
            if track.track_key in self._recent_keys:
                score -= 0.85
            if track.artist and track.artist.lower() in recent_artists:
                score -= 0.65
            rating_avg = tags.get("rating_avg")
            if isinstance(rating_avg, (int, float)):
                score += (float(rating_avg) - 3.0) * 0.25
            if self.settings.harmonic_mixing and self._last_camelot:
                cand_cam = to_camelot(tags.get("musical_key"), tags.get("key_scale"))
                score += harmonic_compatibility(self._last_camelot, cand_cam) * 0.6
            score += random.uniform(0.0, 0.35)
            scored.append((score, track))

        if not scored:
            return None
        scored.sort(key=lambda pair: -pair[0])
        chosen = scored[0][1]
        self._recent_keys.append(chosen.track_key)
        if chosen.artist:
            self._recent_artists.append(chosen.artist)
        tags = tags_by_key.get(chosen.track_key) or {}
        self._last_camelot = to_camelot(tags.get("musical_key"), tags.get("key_scale"))
        return chosen

    def _pick_seed_query(self) -> str:
        candidates = [
            *(q.strip() for q in self.settings.youtube_seed_queries if q.strip()),
            *(g.strip() for g in self.settings.genre_filter if g.strip()),
            *(t.strip() for t in self.settings.bumper_topics if t.strip()),
        ]
        return random.choice(candidates) if candidates else ""

    async def on_player_idle(self) -> Track | None:
        if not self.enabled or not self.settings.dead_air_fill:
            return None
        nxt: Track | None = None
        want_external = (
            self.settings.youtube_seed_ratio > 0.0
            and self.external_resolver is not None
            and random.random() < self.settings.youtube_seed_ratio
        )
        if want_external and self.external_resolver is not None:
            seed_q = self._pick_seed_query()
            if seed_q:
                cand = await self.external_resolver(seed_q)
                if (
                    cand is not None
                    and not self.db.is_blacklisted(cand.track_key)
                    and self.music.check_genre_allowed(cand)[0]
                ):
                    nxt = cand
        if nxt is None:
            nxt = self.pick_next_track()
        if nxt is None and self.external_resolver is not None:
            seed_q = self._pick_seed_query()
            if seed_q:
                cand = await self.external_resolver(seed_q)
                if (
                    cand is not None
                    and not self.db.is_blacklisted(cand.track_key)
                    and self.music.check_genre_allowed(cand)[0]
                ):
                    nxt = cand
        if nxt is None:
            return None

        self.tracks_since_bumper += 1
        if self.tracks_since_bumper >= self.settings.bumper_every_n_tracks:
            self.tracks_since_bumper = 0
            jingle = self.pick_audio_bumper()
            if jingle is not None:
                await self.music.enqueue(jingle, play_now=True)
                await self.music.enqueue(nxt, play_next=True)
                return nxt
            if self.speak_callback is not None:
                bumper = await self.compose_bumper(nxt)
                await self.speak_callback(bumper)

        await self.music.enqueue(nxt, play_now=True)
        return nxt

    async def compose_bumper(self, upcoming: Track) -> str:
        fallback = self._compose_bumper_static(upcoming)
        if not self.settings.llm_bumpers or self.llm is None or not getattr(self.llm.settings, "enabled", False):
            return fallback
        topics = [t.strip() for t in self.settings.bumper_topics if t.strip()]
        kg_rows = self.db.search_kg_facts("", limit=3)
        notes: list[str] = []
        if topics:
            notes.append("Station topics: " + ", ".join(topics))
        if kg_rows:
            notes.append("Recent org updates: " + "; ".join(f"{r['subject']}: {r['fact']}" for r in kg_rows))
        if not notes:
            return fallback
        station = self.settings.station_name or "Moneypenny Ops Radio"
        track_desc = f"{upcoming.title} by {upcoming.artist}" if upcoming.artist else upcoming.title
        prompt = (
            f"Write a punchy 2-sentence radio DJ station bumper for '{station}' introducing "
            f"upcoming track '{track_desc}', weaving in one brief detail from:\n" + "\n".join(notes)
        )
        reply = await self.llm.chat(prompt, session_key="radio:bumper", fresh=True)
        if reply and not reply.startswith("Unable to reach LLM") and not reply.startswith("AI assistant is disabled"):
            return reply
        return fallback

    def _compose_bumper_static(self, upcoming: Track) -> str:
        station = self.settings.station_name or "Moneypenny Ops Radio"
        if upcoming.artist:
            return f"You're tuned to {station}. Up next: {upcoming.title} by {upcoming.artist}."
        return f"You're tuned to {station}. Coming up next: {upcoming.title}."
