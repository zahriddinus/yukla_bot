"""
services/shortener.py — short URL generation (F14).

Turns a long link into a short one using the free, keyless
is.gd API. Falls back to v.gd when is.gd is unreachable.
"""

from __future__ import annotations

import asyncio
import logging

import aiohttp

logger = logging.getLogger(__name__)

# TTL for the in-memory cache (URL -> short link)
_CACHE_TTL = 3600.0
_CACHE_MAX = 512            # hard cap so the cache cannot grow unbounded
_CACHE: dict[str, tuple[float, str]] = {}


def _prune_cache(now: float) -> None:
    """Drop expired entries, then the oldest ones once over the cap."""
    expired = [url for url, (ts, _short) in _CACHE.items() if now - ts >= _CACHE_TTL]
    for url in expired:
        _CACHE.pop(url, None)
    while len(_CACHE) > _CACHE_MAX:
        oldest = min(_CACHE, key=lambda url: _CACHE[url][0])
        _CACHE.pop(oldest, None)


async def shorten_url(url: str, timeout: float = 6.0) -> str:
    """
    Shorten *url* (keyless, no token).

    Returns the short link, or the original *url* unchanged when the
    shortening services are unreachable (never raises).
    """
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        return url

    import time

    now = time.monotonic()
    cached = _CACHE.get(url)
    if cached is not None and now - cached[0] < _CACHE_TTL:
        return cached[1]

    if len(_CACHE) >= _CACHE_MAX:
        _prune_cache(now)

    try:
        for service in ("https://is.gd/create.php", "https://v.gd/create.php"):
            params = {"format": "simple", "url": url}
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
                    async with session.get(service, params=params) as resp:
                        if resp.status != 200:
                            continue
                        short = (await resp.text()).strip()
                        if short.startswith("http://") or short.startswith("https://"):
                            _CACHE[url] = (now, short)
                            return short
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                logger.debug("Shorten service %s failed", service, exc_info=True)
    except Exception:  # noqa: BLE001
        logger.debug("Shorten failed", exc_info=True)

    _CACHE[url] = (now, url)
    return url


__all__ = ["shorten_url"]