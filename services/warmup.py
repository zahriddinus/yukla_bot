"""
services/warmup.py — one-time startup warmup (FIX 8).

The very first download / recognition of a freshly started bot is noticeably
slower because Python has to import heavy native-backed libraries and spin up
their runtime the first time they are used:

  * yt-dlp  — importing + constructing a YoutubeDL instance
  * pydub   — a shazamio dependency; importing it is expensive
  * shazamio — the Shazam client used for recognition
  * ffmpeg  — spawning the binary for the first time

Doing this once during startup (in a worker thread so polling is not delayed)
moves that cost off the user's first request.
"""

from __future__ import annotations

import asyncio
import logging
import time

from services import audio_utils

logger = logging.getLogger(__name__)


def _warm_sync() -> None:
    """Import and initialise the heavy libraries (blocking — run in a thread)."""
    # --- yt-dlp --------------------------------------------------------- #
    start = time.perf_counter()
    try:
        import yt_dlp

        # Constructing an instance compiles the extractor registry.
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True}):
            pass
        logger.info("Warmup: yt-dlp ready (%.3fs)", time.perf_counter() - start)
    except Exception:  # noqa: BLE001 - warmup must never crash startup
        logger.exception("Warmup: yt-dlp initialisation failed")

    # --- impersonate target (TikTok / Snapchat TLS) --------------------- #
    try:
        from services.downloader import _DEFAULT_IMPERSONATE

        if _DEFAULT_IMPERSONATE is not None:
            logger.info("Warmup: impersonate target %s", _DEFAULT_IMPERSONATE)
        else:
            logger.warning("Warmup: no impersonate target — TikTok may fail")
    except Exception as exc:  # noqa: BLE001
        logger.debug("Warmup: impersonate check skipped (%s)", exc)

    # --- shazamio + pydub ---------------------------------------------- #
    start = time.perf_counter()
    try:
        from shazamio import Shazam

        Shazam()
        logger.info("Warmup: shazamio ready (%.3fs)", time.perf_counter() - start)
    except Exception:  # noqa: BLE001
        logger.exception("Warmup: shazamio initialisation failed")

    # --- ffmpeg --------------------------------------------------------- #
    if audio_utils.ffmpeg_available():
        logger.info("Warmup: ffmpeg found in PATH")
    else:
        logger.warning(
            "Warmup: ffmpeg NOT found in PATH — effects / audio extraction "
            "will fail until it is installed"
        )


async def warmup() -> None:
    """Run the library warmup off the event loop (best effort)."""
    await asyncio.to_thread(_warm_sync)


__all__ = ["warmup"]
