"""
services/recognizer.py — Shazam music recognition service.

Supports all recognition sources required by the bot:
  * voice message / audio file / video / video note  -> ShazamIO
  * song title or artist (text search)               -> ShazamIO search
  * song lyrics (text)                               -> lrclib.net public API

The result always contains: title, artist, album cover URL,
Spotify / YouTube links and (when available) the lyrics.
"""

from __future__ import annotations

import asyncio
import logging
import math
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import aiohttp
from aiohttp_retry import ExponentialRetry
from shazamio import Shazam
from shazamio.client import HTTPClient
from shazamio.exceptions import RateLimited

from services import audio_utils

logger = logging.getLogger(__name__)

# Multi-window recognition: a clip is sampled at several points, so a song
# that starts after an intro / talking is still found, and a video with
# several songs returns each of them.
#
# Shazam rate-limits per IP: about 3 quick lookups, then "429 RateLimited"
# for roughly a minute (measured on the server). The whole bot shares one
# IP, so lookups are serialized bot-wide, spaced out, and capped per clip.
SAMPLE_SECONDS = 12       # one Shazam sample (it needs ~5-12 s)
SECONDS_PER_WINDOW = 25   # one window per ~25 s of media...
MAX_WINDOWS = 3           # ...at most 3 (start / middle / end): rate limit
MAX_SONGS = 3             # distinct songs returned at most
SHORT_CLIP = 40.0         # <= this: stop at the first song found
_LOOKUP_TIMEOUT = 20.0    # one lookup, retries included
_NEED_WAIT = 30.0         # max wait for a token when nothing was found yet
_SHAZAM_GATE = asyncio.Semaphore(1)  # one lookup at a time, bot-wide


class _TokenBucket:
    """
    Bot-wide Shazam budget: BURST lookups at once, one more every REFILL s.

    A lookup that the user NEEDS (no song found yet) waits for a token; a
    BONUS lookup (more songs in a long video) runs only if one is free right
    now, so it never delays anybody else's recognition.
    """

    BURST = 3
    REFILL = 20.0       # ~3 lookups / minute, what Shazam tolerated
    PENALTY = 30.0      # after a 429: no new tokens for this long

    def __init__(self) -> None:
        self._tokens = float(self.BURST)
        self._stamp = 0.0
        self._blocked_until = 0.0

    def _refill(self, now: float) -> None:
        if not self._stamp:
            self._stamp = now
        if now < self._blocked_until:
            self._stamp = self._blocked_until
            return
        self._tokens = min(self.BURST, self._tokens + (now - self._stamp) / self.REFILL)
        self._stamp = now

    def try_take(self) -> bool:
        now = asyncio.get_running_loop().time()
        self._refill(now)
        if self._tokens >= 1.0:
            self._tokens -= 1.0
            return True
        return False

    async def take(self, max_wait: float) -> bool:
        deadline = asyncio.get_running_loop().time() + max_wait
        while not self.try_take():
            now = asyncio.get_running_loop().time()
            if now >= deadline:
                return False
            ready_at = max(self._blocked_until, self._stamp + (1.0 - self._tokens) * self.REFILL)
            await asyncio.sleep(min(max(ready_at - now, 0.2), deadline - now))
        return True

    def penalize(self) -> None:
        """Shazam said 429: empty the bucket and pause the refill."""
        now = asyncio.get_running_loop().time()
        self._tokens = 0.0
        self._blocked_until = now + self.PENALTY
        self._stamp = self._blocked_until


_budget = _TokenBucket()


def window_offsets(duration: float) -> list[float]:
    """
    Start offsets (seconds) of the samples for a media of `duration`.

    Short or unknown-length media -> one sample from the start. Longer media
    -> evenly spread samples, the first at 0 s and the last ending at the end.
    """
    if duration <= SAMPLE_SECONDS + 3:
        return [0.0]
    count = min(MAX_WINDOWS, max(2, math.ceil(duration / SECONDS_PER_WINDOW)))
    last = duration - SAMPLE_SECONDS
    return [round(last * i / (count - 1), 1) for i in range(count)]


def fmt_offset(seconds: float) -> str:
    """12.0 -> '0:12', 75.4 -> '1:15'."""
    total = int(seconds)
    return f"{total // 60}:{total % 60:02d}"

# Public lyrics API — no key required
LRCLIB_URL = "https://lrclib.net/api/get"


class RecognitionError(Exception):
    """Raised when recognition fails. `key` points to a locale message key."""

    def __init__(self, key: str = "shazam_not_found", detail: str = "") -> None:
        super().__init__(detail or key)
        self.key = key
        self.detail = detail


@dataclass
class SongResult:
    """Structured description of a recognized / searched song."""

    title: str = ""
    artist: str = ""
    album: str = ""
    image_url: str = ""
    shazam_url: str = ""
    spotify_url: str = ""
    youtube_url: str = ""
    lyrics: str = ""
    genre: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def summary(self) -> str:
        """Short one-line summary: "Title — Artist"."""
        return f"{self.title} — {self.artist}" if self.title else ""


class Recognizer:
    """Async music recognizer built on top of ShazamIO."""

    def __init__(self) -> None:
        """Create the shared Shazam client (it is safe to reuse)."""
        # shazamio's default retries a 429 up to 20 times with waits of up to
        # 60 s, so one lookup could hang for a minute. Retry briefly instead
        # (~1 + 2 + 4 s) and let the caller report "busy".
        self._shazam = Shazam(
            http_client=HTTPClient(
                retry_options=ExponentialRetry(
                    attempts=4, start_timeout=1.0, max_timeout=4.0,
                    statuses={429, 500, 502, 503, 504},
                )
            )
        )

    async def _lookup(self, path: Path) -> dict[str, Any]:
        """One Shazam lookup (one at a time bot-wide). 429 -> budget penalty."""
        async with _SHAZAM_GATE:
            try:
                return await asyncio.wait_for(self._shazam.recognize(str(path)), _LOOKUP_TIMEOUT)
            except RateLimited:
                _budget.penalize()
                raise

    # ------------------------------------------------------------------ #
    # Internal helpers
    # ------------------------------------------------------------------ #
    async def _ensure_audio(self, source: Path) -> tuple[Path, bool]:
        """
        Make sure the input is an audio file.
        Voice messages are already .oga/.ogg, videos must be converted first.
        """
        suffix = source.suffix.lower()
        if suffix in {".oga", ".ogg", ".mp3", ".m4a", ".wav", ".flac", ".opus"}:
            return source, False
        # Video / unknown container -> extract audio track with ffmpeg
        audio = await audio_utils.extract_audio(source)
        return audio, True

    async def _cut_window(self, source: Path, offset: float, index: int) -> Optional[Path]:
        """
        Cut one SAMPLE_SECONDS mono mp3 window starting at `offset` seconds.

        Shazam needs only ~5-12 s, so a short window keeps the upload and the
        lookup fast. `-ss` before `-i` seeks without decoding the whole file.
        Returns None when ffmpeg fails (e.g. offset past the end).
        """
        dest = source.with_name(f"win{index}_{uuid.uuid4().hex[:8]}_{source.stem[:40]}.mp3")
        try:
            code, _out, err = await audio_utils.run_ffmpeg(
                [
                    "ffmpeg", "-y", "-ss", f"{offset:.1f}", "-i", str(source),
                    "-t", str(SAMPLE_SECONDS), "-vn", "-ar", "44100", "-ac", "1",
                    "-b:a", "128k", str(dest),
                ],
                timeout=60,
            )
        except Exception as exc:  # noqa: BLE001 - ffmpeg missing / timeout
            logger.warning("Audio window cut failed at %.1fs: %s", offset, exc)
            return None
        if code != 0 or not dest.exists() or dest.stat().st_size < 1024:
            logger.debug("ffmpeg window %.1fs failed: %s", offset, err[-300:])
            dest.unlink(missing_ok=True)
            return None
        return dest

    @staticmethod
    def _build_song(raw: dict[str, Any]) -> SongResult:
        """Convert a Shazam API response into a SongResult."""
        track = raw.get("track") or raw
        title = str(track.get("title") or "")
        artist = str(track.get("subtitle") or track.get("artist") or "")

        image_url = ""
        images = track.get("images") or {}
        if isinstance(images, dict):
            image_url = str(
                images.get("coverart") or images.get("coverartHq") or ""
            )
        elif track.get("share") and isinstance(track["share"].get("image"), str):
            image_url = track["share"]["image"]
        if not image_url:
            for section in track.get("sections") or []:
                for meta in section.get("metapages") or []:
                    if meta.get("image"):
                        image_url = str(meta["image"])
                        break

        shazam_url = str((track.get("share") or {}).get("subject") or "")
        hub = track.get("hub") or {}
        spotify_url = ""
        youtube_url = ""
        for action in hub.get("actions") or []:
            uri = str(action.get("uri") or "")
            if "spotify" in uri:
                spotify_url = uri
            elif "youtube" in uri or "music.youtube" in uri:
                youtube_url = uri
        # Fallback: build links from title/artist
        if not spotify_url:
            spotify_url = f"https://open.spotify.com/search/{title}%20{artist}"
        if not youtube_url:
            youtube_url = (
                f"https://music.youtube.com/search?q={title}%20{artist}"
            )

        genre = str(track.get("genres") or {})
        if isinstance(track.get("genres"), list):
            genre = ", ".join(track["genres"])

        return SongResult(
            title=title,
            artist=artist,
            album=str(track.get("album") or ""),
            image_url=image_url,
            shazam_url=shazam_url,
            spotify_url=spotify_url,
            youtube_url=youtube_url,
            genre=genre,
            extra={"shazam_id": track.get("key")},
        )

    @staticmethod
    def _iter_tracks(raw: dict[str, Any]) -> list[dict[str, Any]]:
        """Extract raw track dicts from any Shazam search response shape."""
        if not raw:
            return []
        if isinstance(raw, list):  # type: ignore[unreachable]
            return [item for item in raw if isinstance(item, dict)]

        candidates: Any = raw.get("tracks") or raw.get("items") or raw.get("hits") or []
        if isinstance(candidates, dict):
            candidates = candidates.get("hits") or candidates.get("items") or []
        if not isinstance(candidates, list):
            return []

        tracks: list[dict[str, Any]] = []
        for item in candidates:
            if not isinstance(item, dict):
                continue
            # Unwrap {"track": {...}} when present
            track = item.get("track") if isinstance(item.get("track"), dict) else item
            if track:
                tracks.append(track)
        return tracks

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #
    async def recognize_all(self, source: Path, max_songs: int = MAX_SONGS) -> list[SongResult]:
        """
        Find every distinct song in a voice message, audio, video or video note.

        The media is sampled at `window_offsets(duration)` (at most
        MAX_WINDOWS) until a song is found; after that, short clips stop and
        long ones keep looking only while the bot-wide Shazam budget has
        spare lookups (see _TokenBucket). Results are de-duplicated and kept
        in the order they occur; `song.extra["at"]` is the offset (seconds) of the
        first sample that matched.

        Raises RecognitionError("shazam_not_found") when nothing matched, or
        RecognitionError("shazam_busy") when Shazam rate-limited us instead.
        """
        audio_path: Optional[Path] = None
        cleanup = False
        try:
            audio_path, cleanup = await self._ensure_audio(source)
            duration = await audio_utils.get_duration(audio_path)
            offsets = window_offsets(duration)
            logger.info("Recognizing %s (%.0fs) in %d window(s)", source.name, duration, len(offsets))

            errors: list[str] = []
            rate_limited = 0
            hits: list[tuple[float, dict[str, Any]]] = []
            for index, offset in enumerate(offsets):
                if hits:
                    # Already have a song: short clips are done; long ones
                    # look further only with spare budget (bonus lookups).
                    if duration <= SHORT_CLIP or len(hits) >= max_songs:
                        break
                    if not _budget.try_take():
                        logger.info("Shazam budget spent: skipping window %.0fs", offset)
                        break
                elif not await _budget.take(_NEED_WAIT):
                    rate_limited += 1
                    errors.append("bot-wide Shazam budget exhausted")
                    break
                window = await self._cut_window(audio_path, offset, index)
                # ffmpeg can fail on odd containers: fall back to the whole
                # file for the first window only.
                target = window or (audio_path if index == 0 else None)
                if target is None:
                    continue
                try:
                    raw = await self._lookup(target)
                except RateLimited as exc:
                    rate_limited += 1
                    errors.append(f"rate limited: {str(exc)[:120]}")
                    continue
                except Exception as exc:  # noqa: BLE001 - network / API / timeout
                    errors.append(f"{type(exc).__name__}: {str(exc)[:160]}")
                    continue
                finally:
                    if window is not None:
                        window.unlink(missing_ok=True)
                if raw and raw.get("track"):
                    hits.append((offset, raw))
        finally:
            if cleanup and audio_path is not None:
                await audio_utils.remove_file(audio_path)

        songs: list[SongResult] = []
        seen: set[str] = set()
        for hit in hits:  # already in offset order
            offset, raw = hit
            song = self._build_song(raw)
            key = str(song.extra.get("shazam_id") or f"{song.title}|{song.artist}".lower())
            if key in seen:
                continue
            seen.add(key)
            song.extra["at"] = offset
            songs.append(song)
            if len(songs) >= max_songs:
                break

        if not songs:
            if errors:
                logger.warning("Shazam: no match, %d/%d window(s) failed: %s",
                               len(errors), len(offsets), errors[0])
            if rate_limited:
                # Shazam refused us: "not found" would be misleading.
                raise RecognitionError("shazam_busy", "; ".join(errors[:2]))
            raise RecognitionError("shazam_not_found", "; ".join(errors[:2]) or "no match")
        return songs

    async def recognize_file(self, source: Path) -> SongResult:
        """The first song found in `source` (see recognize_all)."""
        return (await self.recognize_all(source, max_songs=1))[0]

    async def search_song(self, query: str) -> list[SongResult]:
        """Search songs by title / artist text (Shazam search API)."""
        try:
            # shazamio >= 0.9 removed search_track(); the iTunes-backed search
            # returns a plain list of Shazam "track" dicts.
            tracks = await self._shazam.search_tracks_via_itunes(query, limit=5)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Shazam text search failed")
            raise RecognitionError("shazam_not_found", str(exc)) from exc

        results: list[SongResult] = []
        for track in (tracks or [])[:5]:
            try:
                results.append(self._build_song({"track": track}))
            except Exception:  # noqa: BLE001 - skip malformed entries
                logger.debug("Skipping malformed search item", exc_info=True)
        return results

    async def fetch_lyrics(self, title: str, artist: str) -> str:
        """Fetch synced/plain lyrics from lrclib.net (public, key-less API)."""
        if not title:
            return ""
        params = {"track_name": title, "artist_name": artist}
        try:
            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(LRCLIB_URL, params=params) as resp:
                    if resp.status != 200:
                        # Retry with plain search endpoint
                        async with session.get(
                            "https://lrclib.net/api/search",
                            params={"q": f"{title} {artist}"},
                        ) as search_resp:
                            if search_resp.status != 200:
                                return ""
                            data = await search_resp.json()
                            if not data:
                                return ""
                            data = data[0]
                    else:
                        data = await resp.json()
            plain = data.get("plainLyrics") or data.get("syncedLyrics") or ""
            return str(plain).strip()
        except Exception as exc:  # noqa: BLE001 - lyrics are optional
            logger.debug("Lyrics fetch failed: %s", exc)
            return ""