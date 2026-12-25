"""
services/speech.py — turn a short voice message into text.

Used when a user *says* what they want ("Yulduz", "Shohruhxon Bevafo")
instead of typing it: the transcript becomes an ordinary music search.

Backend: Google Cloud Speech-to-Text (official REST API, the owner's own API
key in GOOGLE_SPEECH_KEY; unset = feature off). One request recognizes the
user's language with a second one as an alternative (uz <-> ru).

Cost control — the API is paid after the monthly free minutes:
  * only the first MAX_SECONDS of audio are sent (voice queries are short);
  * at most SPEECH_DAILY_LIMIT requests a day (persisted in the bot_state
    table, so restarts do not reset it); past it voice notes go to Shazam only;
  * repeated errors (key revoked, billing off) pause the feature for a while.

Everything fails soft: any error, timeout or empty answer returns None and
the caller keeps the old behaviour. Audio is converted in memory, never stored.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import time
from datetime import date
from pathlib import Path
from typing import Optional

import aiohttp

from config import settings
from database import AsyncSessionLocal
from database import crud
from services.audio_utils import _resolve_exe, ffmpeg_available

logger = logging.getLogger(__name__)

MAX_SECONDS = 15                 # longer voice notes are songs, not queries
DAILY_LIMIT = int(os.getenv("SPEECH_DAILY_LIMIT", "150") or 0)
_ENDPOINT = "https://speech.googleapis.com/v1p1beta1/speech:recognize"
_TIMEOUT = aiohttp.ClientTimeout(total=10)
_FFMPEG_TIMEOUT = 20
_STATE_KEY = "speech_usage"      # "YYYY-MM-DD:count"

# Bot language -> (primary, alternative) recognition languages.
_LANGS: dict[str, tuple[str, str]] = {
    "uz": ("uz-UZ", "ru-RU"),
    "ru": ("ru-RU", "uz-UZ"),
    "en": ("en-US", "uz-UZ"),
}

# After repeated failures stop calling for a while (and log it once).
_FAIL_LIMIT = 5
_PAUSE_SECONDS = 30 * 60
_failures = 0
_paused_until = 0.0
_usage_lock = asyncio.Lock()


def enabled() -> bool:
    """True when speech recognition is configured and not paused."""
    return bool(settings.google_speech_key) and time.monotonic() >= _paused_until


async def _take_quota() -> bool:
    """Count one request against today's limit; False when it is used up."""
    if DAILY_LIMIT <= 0:
        return True
    today = date.today().isoformat()
    async with _usage_lock:
        try:
            async with AsyncSessionLocal() as session:
                raw = await crud.get_state(session, _STATE_KEY) or ""
                day, _sep, count = raw.partition(":")
                used = int(count) if day == today and count.isdigit() else 0
                if used >= DAILY_LIMIT:
                    return False
                await crud.set_state(session, _STATE_KEY, f"{today}:{used + 1}")
                if used + 1 == DAILY_LIMIT:
                    logger.warning("speech: daily limit of %d requests reached", DAILY_LIMIT)
                return True
        except Exception:  # noqa: BLE001 - never block on bookkeeping
            logger.exception("speech: usage counter failed")
            return True


async def _to_flac(path: Path) -> Optional[bytes]:
    """First MAX_SECONDS of `path` as 16 kHz mono FLAC bytes (stdout, no file)."""
    if not ffmpeg_available():
        return None
    process = await asyncio.create_subprocess_exec(
        _resolve_exe("ffmpeg"), "-hide_banner", "-loglevel", "error",
        "-i", str(path), "-t", str(MAX_SECONDS), "-vn",
        "-ac", "1", "-ar", "16000", "-c:a", "flac", "-f", "flac", "pipe:1",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        data, err = await asyncio.wait_for(process.communicate(), timeout=_FFMPEG_TIMEOUT)
    except asyncio.TimeoutError:
        process.kill()
        await process.communicate()
        logger.warning("speech: ffmpeg timed out")
        return None
    if process.returncode != 0 or not data:
        logger.info("speech: ffmpeg failed: %s", err.decode(errors="ignore")[-200:])
        return None
    return data


def _best_transcript(payload: dict) -> str:
    """Highest-ranked transcript of the first result, or ""."""
    for result in payload.get("results") or []:
        for alt in result.get("alternatives") or []:
            text = (alt.get("transcript") or "").strip()
            if text:
                return text
    return ""


async def transcribe(path: Path, language: str = "uz") -> Optional[str]:
    """
    Text spoken in `path`, or None (not configured, limit reached, nothing
    heard, any error).

    Args:
        path: audio / voice file (any format ffmpeg reads).
        language: the user's bot language (uz / ru / en).
    """
    global _failures, _paused_until
    if not enabled():
        return None
    audio = await _to_flac(path)
    if not audio:
        return None
    if not await _take_quota():
        return None

    primary, alternative = _LANGS.get(language, _LANGS["uz"])
    body = {
        "config": {
            "encoding": "FLAC",
            "sampleRateHertz": 16000,
            "languageCode": primary,
            "alternativeLanguageCodes": [alternative],
            "maxAlternatives": 1,
            "profanityFilter": False,     # song titles
        },
        "audio": {"content": base64.b64encode(audio).decode("ascii")},
    }
    started = time.monotonic()
    try:
        async with aiohttp.ClientSession(timeout=_TIMEOUT) as session:
            async with session.post(
                _ENDPOINT, params={"key": settings.google_speech_key}, json=body
            ) as resp:
                payload = await resp.json(content_type=None)
                if resp.status != 200:
                    error = (payload or {}).get("error", {})
                    raise RuntimeError(f"HTTP {resp.status} {error.get('status', '')}: "
                                       f"{str(error.get('message', ''))[:200]}")
    except Exception as exc:  # noqa: BLE001 - fail soft
        _failures += 1
        logger.warning("speech: request failed (%s/%s): %s", _failures, _FAIL_LIMIT, exc)
        if _failures >= _FAIL_LIMIT:
            _failures = 0
            _paused_until = time.monotonic() + _PAUSE_SECONDS
            logger.error("speech: paused for %d min after repeated failures",
                         _PAUSE_SECONDS // 60)
        return None

    _failures = 0
    text = _best_transcript(payload or {})
    logger.info("speech: %r (%s, %.1fs)", text, primary, time.monotonic() - started)
    return text[:100] or None


__all__ = ["transcribe", "enabled", "MAX_SECONDS"]
