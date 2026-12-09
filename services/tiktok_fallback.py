"""
services/tiktok_fallback.py — TikTok when tiktok.com is unreachable.

TikTok is blocked on some networks (e.g. in Uzbekistan): yt-dlp then times
out on every link. The public tikwm.com API is still reachable and returns
the video metadata plus direct media URLs on TikTok's CDN. The CDN itself is
blocked too, so the bot does NOT download those URLs — it hands them to
Telegram ("send by URL"), and Telegram's servers fetch the file. Telegram
accepts up to 20 MB this way, which covers normal TikTok clips.

`direct_blocked()` remembers for 30 minutes that tiktok.com timed out, so
later links skip the slow yt-dlp attempt and go straight to tikwm.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import aiohttp

logger = logging.getLogger(__name__)

TIKWM_API = "https://www.tikwm.com/api/"
_BLOCK_TTL = 6 * 60 * 60
_blocked_until = 0.0

# Signs that the site itself could not be reached (not a bad link).
_NETWORK_MARKERS = (
    "timed out", "transporterror", "connection reset", "connection refused",
    "name or service not known", "getaddrinfo", "curl: (28)", "curl: (7)",
    "curl: (35)", "curl: (56)", "network is unreachable",
)


def is_network_error(text: str) -> bool:
    lowered = (text or "").lower()
    return any(m in lowered for m in _NETWORK_MARKERS)


def mark_blocked() -> None:
    """Remember that tiktok.com is unreachable from this host."""
    global _blocked_until
    if time.monotonic() >= _blocked_until:
        logger.warning("tiktok.com unreachable — using tikwm fallback for %d h", _BLOCK_TTL // 3600)
    _blocked_until = time.monotonic() + _BLOCK_TTL


def direct_blocked() -> bool:
    return time.monotonic() < _blocked_until


async def check_reachable(timeout: float = 5.0) -> bool:
    """
    Startup probe: can this host reach tiktok.com at all? If not, mark it
    blocked right away so the first user does not wait for yt-dlp timeouts.
    """
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
            async with session.head("https://www.tiktok.com/", allow_redirects=True) as resp:
                logger.info("tiktok.com reachable (HTTP %s)", resp.status)
                return True
    except Exception as exc:  # noqa: BLE001
        logger.info("tiktok.com check failed (%s)", type(exc).__name__)
        mark_blocked()
        return False


@dataclass
class TikTokInfo:
    id: str
    title: str
    author: str
    author_id: str
    duration: int
    cover: str
    video_url: str            # no-watermark MP4
    video_url_hd: str
    music_url: str
    music_title: str
    music_author: str
    music_is_original: bool
    images: list[str] = field(default_factory=list)  # photo slideshow

    @property
    def is_slideshow(self) -> bool:
        return bool(self.images)


def _abs(url: Any) -> str:
    url = str(url or "")
    return f"https://www.tikwm.com{url}" if url.startswith("/") else url


async def fetch_info(url: str, timeout: float = 20.0) -> Optional[TikTokInfo]:
    """Metadata + media URLs from tikwm, or None."""
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
            async with session.get(
                TIKWM_API, params={"url": url, "hd": "1"},
                headers={"User-Agent": "Mozilla/5.0"},
            ) as resp:
                payload = await resp.json(content_type=None)
    except Exception as exc:  # noqa: BLE001 - fallback of a fallback
        logger.warning("tikwm request failed for %s: %s", url, exc)
        return None
    if not isinstance(payload, dict) or payload.get("code") != 0 or not payload.get("data"):
        logger.info("tikwm: no data for %s (%s)", url, payload.get("msg") if isinstance(payload, dict) else payload)
        return None
    d = payload["data"]
    author = d.get("author") or {}
    music = d.get("music_info") or {}
    return TikTokInfo(
        id=str(d.get("id") or ""),
        title=str(d.get("title") or "").strip(),
        author=str(author.get("nickname") or ""),
        author_id=str(author.get("unique_id") or ""),
        duration=int(d.get("duration") or 0),
        cover=_abs(d.get("cover") or d.get("origin_cover")),
        video_url=_abs(d.get("play")),
        video_url_hd=_abs(d.get("hdplay")),
        music_url=_abs(d.get("music") or music.get("play")),
        music_title=str(music.get("title") or ""),
        music_author=str(music.get("author") or ""),
        music_is_original=bool(music.get("original")),
        images=[_abs(u) for u in (d.get("images") or []) if u],
    )


__all__ = ["TikTokInfo", "fetch_info", "is_network_error", "mark_blocked", "direct_blocked", "check_reachable"]
