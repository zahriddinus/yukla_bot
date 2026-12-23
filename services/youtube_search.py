"""
services/youtube_search.py — fast music search via YouTube Data API v3.

The yt-dlp `ytsearchN:` fallback (handlers/search.py `_search_sync`) fetches
the full YouTube HTML page and parses `ytInitialData`, which takes 3-8 s.
When `YOUTUBE_API_KEY` is configured, `search_via_api` hits Google's official
endpoint instead and typically returns in 200-500 ms.

Quota: 100 units per `search` call + 1 unit per `videos` call.
The free tier is 10,000 units/day (~100 searches/day).

Every failure is swallowed and reported as an empty list, so callers can
transparently fall back to yt-dlp.
"""

from __future__ import annotations

import html
import logging
import re
import time

import aiohttp

logger = logging.getLogger(__name__)

YT_API_BASE = "https://www.googleapis.com/youtube/v3"

__all__ = ["search_via_api"]


async def search_via_api(
    query: str, limit: int = 8, api_key: str = ""
) -> list[dict]:
    """
    Fast search via YouTube Data API v3.

    Returns [] on any failure (caller falls back to yt-dlp).
    Each item: {title, duration, url, uploader}
    """
    if not api_key or not query:
        return []

    started = time.monotonic()
    timeout = aiohttp.ClientTimeout(total=3)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            # Step 1: search (100 quota units).
            async with session.get(
                f"{YT_API_BASE}/search",
                params={
                    "part": "snippet",
                    "q": query,
                    "type": "video",
                    "maxResults": max(1, min(limit, 50)),  # same 100-unit cost up to 50
                    "key": api_key,
                    "safeSearch": "none",
                },
            ) as resp:
                if resp.status != 200:
                    logger.warning(
                        "YouTube API search HTTP %s for %r", resp.status, query
                    )
                    return []
                data = await resp.json()

            items = data.get("items", [])
            video_ids = [
                it["id"]["videoId"]
                for it in items
                if it.get("id", {}).get("videoId")
            ]
            if not video_ids:
                return []

            # Step 2: durations in one batched call (1 quota unit).
            durations: dict[str, int] = {}
            async with session.get(
                f"{YT_API_BASE}/videos",
                params={
                    "part": "contentDetails",
                    "id": ",".join(video_ids),
                    "key": api_key,
                },
            ) as resp:
                if resp.status == 200:
                    vdata = await resp.json()
                    for v in vdata.get("items", []):
                        durations[v["id"]] = _parse_iso_duration(
                            v.get("contentDetails", {}).get("duration", "")
                        )
    except Exception as exc:  # noqa: BLE001 - any failure -> yt-dlp fallback
        logger.debug("YouTube API request failed (%s) for %r", exc, query)
        return []

    results: list[dict] = []
    for it in items:
        vid = it.get("id", {}).get("videoId")
        if not vid:
            continue
        sn = it.get("snippet", {})
        dur = durations.get(vid, 0)
        # Albums / mixes are kept; services.search_rank drops only > 2 h.
        results.append(
            {
                # The Data API returns HTML-escaped text ("Ulug&#39;bek").
                "title": html.unescape(sn.get("title") or "") or "Noma'lum",
                "duration": dur,
                "url": f"https://www.youtube.com/watch?v={vid}",
                "uploader": html.unescape(sn.get("channelTitle") or ""),
            }
        )

    if results:
        logger.info(
            "Fast search via API: %d results in %.0f ms for %r",
            len(results),
            (time.monotonic() - started) * 1000,
            query,
        )
    return results


def _parse_iso_duration(iso: str) -> int:
    """Parse ISO-8601 duration (PT1H2M3S) -> seconds (3723)."""
    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso or "")
    if not m:
        return 0
    h, mi, s = (int(x or 0) for x in m.groups())
    return h * 3600 + mi * 60 + s


# --------------------------------------------------------------------------- #
# Self-check (run: python -m services.youtube_search)
# --------------------------------------------------------------------------- #
if __name__ == "__main__":  # pragma: no cover - manual smoke test
    import asyncio

    cases = {
        "PT1H2M3S": 3723,
        "PT3M20S": 200,
        "PT45S": 45,
        "PT1H": 3600,
        "PT0S": 0,
        "": 0,
        "garbage": 0,
    }
    for iso, expected in cases.items():
        got = _parse_iso_duration(iso)
        assert got == expected, f"{iso!r} -> {got} (expected {expected})"

    # No API key -> empty list (no network), which triggers yt-dlp fallback.
    assert asyncio.run(search_via_api("test", api_key="")) == []

    print("youtube_search self-check OK")
