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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import aiohttp
from shazamio import Shazam

from services import audio_utils

logger = logging.getLogger(__name__)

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
        self._shazam = Shazam()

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

    async def _trim_audio(self, source: Path, duration: int = 15) -> Path:
        """
        Shazam aniqligi uchun faqat dastlabki 15 soniyani qirqib oladi.
        Bu yuklash va tekshirish vaqtini sezilarli qisqartiradi.
        """
        dest = source.with_name(f"trim_{source.stem}.mp3")
        try:
            process = await asyncio.create_subprocess_exec(
                "ffmpeg", "-y", "-i", str(source), "-ss", "0", "-t", str(duration),
                "-vn", "-ar", "44100", "-ac", "1", "-b:a", "128k", str(dest),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL
            )
            await process.communicate()
            if process.returncode == 0 and dest.exists():
                return dest
        except Exception as exc:
            logger.warning("Audio trim failed: %s", exc)
        
        # Agar qirqishda xato bo'lsa, asl faylni qaytaramiz
        return source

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
    async def recognize_file(self, source: Path) -> SongResult:
        """
        Recognize a song from a voice message, audio file, video or video note.
        """
        audio_path: Optional[Path] = None
        trimmed_path: Optional[Path] = None
        cleanup = False
        try:
            # 1. Videodan audio ajratib olish (agar kerak bo'lsa)
            audio_path, cleanup = await self._ensure_audio(source)

            # 2. TEZLASHTIRISH: Audioni 15 soniyaga qirqamiz!
            trimmed_path = await self._trim_audio(audio_path, duration=15)

            logger.info("Recognizing %s with Shazam", trimmed_path.name)
            raw = await self._shazam.recognize(str(trimmed_path))
        except RecognitionError:
            raise
        except Exception as exc:  # noqa: BLE001 - network / API errors
            logger.exception("Shazam recognition failed")
            raise RecognitionError("shazam_not_found", str(exc)) from exc
        finally:
            # Vaqtinchalik fayllarni tozalash
            if cleanup and audio_path is not None:
                await audio_utils.remove_file(audio_path)
            if trimmed_path is not None and trimmed_path != audio_path and trimmed_path.exists():
                try:
                    trimmed_path.unlink()
                except Exception:
                    pass

        if not raw or not raw.get("track"):
            raise RecognitionError("shazam_not_found", "empty response")

        song = self._build_song(raw)
        # Fetch lyrics in the background
        lyrics_task = asyncio.create_task(self.fetch_lyrics(song.title, song.artist))
        return song, lyrics_task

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