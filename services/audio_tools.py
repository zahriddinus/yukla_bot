"""
services/audio_tools.py — everything the bot can DO with an audio file.

Single home for:
  * the ffmpeg effect filters (used by the audio-tools menu AND by
    handlers/effects.py, so one effect sounds the same everywhere);
  * the quiz snippet (a voice clip of the song's loudest part);
  * the short tokens used in callback buttons to point at an audio file.

Tokens (Telegram limits callback_data to 64 bytes):
  * 16 hex chars  -> sha256 of a file NAME inside the downloads folder.
                    Stateless, so buttons survive a bot restart.
  * "c<id>"       -> a media_cache row; the audio is (re)downloaded from
                    Telegram by file_id when no local copy exists.
"""

from __future__ import annotations

import array
import asyncio
import hashlib
import logging
import sys
import uuid
from pathlib import Path
from typing import Any, Optional

from config import settings
from services.audio_utils import _resolve_exe, run_ffmpeg

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Effects
# --------------------------------------------------------------------------- #
# key -> ffmpeg audio filter. `aresample=44100` first makes asetrate-based
# pitch shifts correct for 48 kHz sources too.
AUDIO_FILTERS: dict[str, str] = {
    # Slowed: lower pitch + slower (the classic "slowed" sound)
    "slow": "aresample=44100,asetrate=44100*0.88,aresample=44100",
    # Slowed + Reverb
    "slowrev": (
        "aresample=44100,asetrate=44100*0.88,aresample=44100,"
        "aecho=0.8:0.9:800:0.3,aecho=0.8:0.88:500:0.2,volume=1.1"
    ),
    # 8D: sound slowly circling around the listener
    "8d": "apulsator=hz=0.09,aecho=0.8:0.88:60:0.4",
    # Concert hall / "Carrazeria" reverb
    "carr": "aecho=0.8:0.9:1000:0.3,aecho=0.8:0.88:600:0.2,volume=1.2",
}

# Locale key of each effect's button / caption label.
EFFECT_LABELS: dict[str, str] = {
    "slow": "effect_slowed",
    "slowrev": "effect_slowed_reverb",
    "8d": "effect_8d",
    "carr": "effect_carrazeria",
}

# Old callback names (buttons on messages sent before the merge).
LEGACY_EFFECTS: dict[str, str] = {"8d": "8d", "hall": "carr", "slowed": "slow"}


def _out(stem: str, suffix: str) -> Path:
    """A unique output path in the downloads folder."""
    return settings.download_path / f"{stem}_{uuid.uuid4().hex[:8]}{suffix}"


async def _ffmpeg(args: list[str], dest: Path, timeout: int = 240) -> Optional[Path]:
    """Run ffmpeg; return `dest` on success, None (and clean up) on failure."""
    try:
        code, _out_text, err = await run_ffmpeg(["ffmpeg", *args], timeout=timeout)
    except Exception:  # noqa: BLE001 - ffmpeg missing / timeout
        logger.exception("ffmpeg failed")
        dest.unlink(missing_ok=True)
        return None
    if code != 0 or not dest.exists() or dest.stat().st_size == 0:
        logger.warning("ffmpeg error (%s): %s", code, err[-400:])
        dest.unlink(missing_ok=True)
        return None
    return dest


async def apply_effect(source: Path, effect: str) -> Optional[Path]:
    """Apply one of AUDIO_FILTERS; returns an MP3, or None on failure."""
    effect = LEGACY_EFFECTS.get(effect, effect)
    af = AUDIO_FILTERS.get(effect)
    if af is None:
        return None
    dest = _out(f"fx_{effect}", ".mp3")
    return await _ffmpeg(
        ["-y", "-i", str(source), "-vn", "-filter:a", af,
         "-c:a", "libmp3lame", "-b:a", "192k", "-f", "mp3", str(dest)],
        dest,
    )


# --------------------------------------------------------------------------- #
# Loudness analysis (quiz snippets start at the loudest part / chorus)
# --------------------------------------------------------------------------- #
async def _loudness_per_second(source: Path) -> list[float]:
    """Mean energy of every second of audio (decoded to 4 kHz mono PCM)."""
    proc = await asyncio.create_subprocess_exec(
        _resolve_exe("ffmpeg"), "-v", "error", "-i", str(source),
        "-vn", "-ac", "1", "-ar", "4000", "-f", "s16le", "-",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        raw, _err = await asyncio.wait_for(proc.communicate(), timeout=120)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return []

    def _compute() -> list[float]:
        samples = array.array("h")
        samples.frombytes(raw[: len(raw) // 2 * 2])
        if sys.byteorder == "big":
            samples.byteswap()
        rate = 4000
        return [
            sum(x * x for x in samples[i : i + rate]) / rate
            for i in range(0, len(samples) - rate + 1, rate)
        ]

    return await asyncio.to_thread(_compute)


def _best_window(energy: list[float], seconds: int) -> int:
    """Start second of the loudest `seconds`-long window (ignores the outro)."""
    if len(energy) <= seconds:
        return 0
    # The last 10% is usually a fade-out; never start there.
    last_start = max(0, int(len(energy) * 0.9) - seconds)
    window = sum(energy[:seconds])
    best, best_start = window, 0
    for start in range(1, last_start + 1):
        window += energy[start + seconds - 1] - energy[start - 1]
        if window > best:
            best, best_start = window, start
    return best_start


async def make_snippet(source: Path, seconds: int = 10) -> Optional[Path]:
    """
    A short voice-message (OGG/Opus) clip from a recognisable part of the song
    (the loudest window — usually the chorus). Used by the quiz game: a voice
    message, unlike an audio file, does not reveal the title.
    """
    try:
        start = _best_window(await _loudness_per_second(source), seconds)
    except Exception:  # noqa: BLE001 - fall back to 30 s in
        start = 30
    dest = _out("snippet", ".ogg")
    return await _ffmpeg(
        ["-y", "-ss", str(start), "-t", str(seconds), "-i", str(source), "-vn",
         "-af", "afade=t=in:st=0:d=0.5", "-ac", "1", "-ar", "48000",
         "-c:a", "libopus", "-b:a", "64k", "-f", "ogg", str(dest)],
        dest,
    )


# --------------------------------------------------------------------------- #
# Tokens -> local audio file
# --------------------------------------------------------------------------- #
def token_for_file(name: str) -> str:
    """Stable 16-char token for a file name in the downloads folder."""
    return hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]


def cached_token(cache_id: int) -> str:
    """Token for audio re-sent from media_cache (no local file)."""
    return f"c{cache_id}"


def _find_file(token: str) -> Optional[Path]:
    """Blocking: the downloads-folder file whose name hashes to `token`."""
    base = settings.download_path.resolve()
    for entry in base.iterdir():
        if entry.is_file() and token_for_file(entry.name) == token:
            return entry
    return None


async def _fetch_cached(cache_id: int, bot: Any) -> Optional[Path]:
    """Local copy of a media_cache audio (downloaded by file_id, <= 20 MB)."""
    # Local imports: database imports config and must not load at import time
    # of light helpers used by scripts.
    from database import AsyncSessionLocal, crud

    path = settings.download_path / f"tgcache_{cache_id}.audio"
    if path.is_file():
        return path
    try:
        async with AsyncSessionLocal() as session:
            row = await crud.get_cached_media_by_id(session, cache_id)
        if row is None or row.media_type != "audio":
            return None
        tg_file = await bot.get_file(row.file_id)
        await bot.download(tg_file, destination=path)
    except Exception:  # noqa: BLE001 - too big / expired file_id / network
        logger.warning("Could not fetch cached audio %s", cache_id, exc_info=True)
        path.unlink(missing_ok=True)
        return None
    return path if path.is_file() else None


async def resolve_audio(token: str, bot: Any = None) -> Optional[Path]:
    """Resolve a button token to a local audio file (or None if gone)."""
    if not token:
        return None
    if token.startswith("c") and token[1:].isdigit():
        return await _fetch_cached(int(token[1:]), bot) if bot else None
    if len(token) != 16:
        return None
    return await asyncio.to_thread(_find_file, token)


__all__ = [
    "AUDIO_FILTERS",
    "EFFECT_LABELS",
    "LEGACY_EFFECTS",
    "apply_effect",
    "make_snippet",
    "token_for_file",
    "cached_token",
    "resolve_audio",
]
