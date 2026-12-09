"""
services/cobalt.py — fast audio via the cobalt.tools API.

cobalt returns a direct (tunnel/redirect) audio URL for a YouTube link in
~0.5-2 s, which we then download with aiohttp. Two API shapes exist in the
wild, so both are tried per instance:

  * v10+ : ``POST {instance}/``          body
           ``{"url","downloadMode","audioFormat","audioBitrate"}``
  * v7/8 : ``POST {instance}/api/json``  body
           ``{"url","isAudioOnly","aFormat","audioBitrate"}``

A 404/405 (or a non-JSON body) on the v10 endpoint triggers the legacy
attempt. Every network failure is swallowed so the caller can fall back to
Piped / Invidious / yt-dlp.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

import aiohttp

logger = logging.getLogger(__name__)

# Public instances change often; override with COBALT_INSTANCES in .env.
# NOTE: api.cobalt.tools now requires auth/self-hosting, and co.wuk.sh is a
# dead legacy domain — community instances (e.g. kwiatekmiki) are usually the
# ones that answer. Order is just a hint; every instance is tried in turn.
DEFAULT_COBALT_INSTANCES: tuple[str, ...] = (
    "https://cobalt-api.kwiatekmiki.com",
    "https://api.cobalt.tools",
    "https://co.wuk.sh",
)

_V10_PAYLOAD = {
    "downloadMode": "audio",
    "audioFormat": "mp3",
    "audioBitrate": "64",
}
_LEGACY_PAYLOAD = {
    "isAudioOnly": True,
    "aFormat": "mp3",
    "audioBitrate": "64",
}
_HEADERS = {"Accept": "application/json", "Content-Type": "application/json"}

__all__ = [
    "CobaltResult",
    "DEFAULT_COBALT_INSTANCES",
    "resolve_audio_via_cobalt",
]


@dataclass
class CobaltResult:
    """A resolved, directly-downloadable audio URL from cobalt."""

    url: str
    title: str = ""
    source: str = "cobalt"


async def _try_request(
    session: aiohttp.ClientSession, endpoint: str, payload: dict
) -> Optional[dict]:
    """
    POST `payload` to `endpoint`.

    Returns the parsed JSON dict, or None when the endpoint is missing
    (404/405), returned non-JSON, or the request failed. None tells the
    caller to try the legacy endpoint next.
    """
    try:
        async with session.post(endpoint, json=payload, headers=_HEADERS) as resp:
            if resp.status in (404, 405):
                return None
            if resp.status != 200:
                logger.warning("cobalt %s HTTP %s", endpoint, resp.status)
                return None
            try:
                data = await resp.json(content_type=None)
            except Exception:  # noqa: BLE001 - non-JSON body -> legacy attempt
                return None
    except Exception as exc:  # noqa: BLE001 - any failure -> try next endpoint
        logger.warning("cobalt %s failed: %s", endpoint, exc)
        return None
    return data if isinstance(data, dict) else None


async def resolve_audio_via_cobalt(
    youtube_url: str,
    instances: Optional[tuple[str, ...]] = None,
    timeout_per_instance: float = 4.0,
) -> Optional[CobaltResult]:
    """
    Resolve a direct audio URL for `youtube_url` via cobalt.

    Tries each instance (v10 endpoint first, then legacy), returning the
    first "tunnel"/"redirect" result. Returns None when everything fails
    or when no instances are configured (empty tuple disables cobalt).
    """
    if instances is None:
        instances = DEFAULT_COBALT_INSTANCES
    if not instances:
        return None

    timeout = aiohttp.ClientTimeout(total=timeout_per_instance)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for instance in instances:
            base = instance.rstrip("/")
            data = await _try_request(
                session, f"{base}/", {**_V10_PAYLOAD, "url": youtube_url}
            )
            if data is None:
                data = await _try_request(
                    session,
                    f"{base}/api/json",
                    {**_LEGACY_PAYLOAD, "url": youtube_url},
                )
            if not data:
                continue
            status = data.get("status")
            url = data.get("url")
            if status in ("tunnel", "redirect") and url:
                logger.info("cobalt %s resolved", instance)
                return CobaltResult(
                    url=str(url),
                    title=str(data.get("filename") or ""),
                    source=f"cobalt:{instance}",
                )
            logger.debug("cobalt %s status=%s (skip)", instance, status)
    return None


# --------------------------------------------------------------------------- #
# Self-check (run: python -m services.cobalt)
# --------------------------------------------------------------------------- #
if __name__ == "__main__":  # pragma: no cover - manual smoke test
    import asyncio

    assert resolve_audio_via_cobalt.__name__ == "resolve_audio_via_cobalt"
    assert DEFAULT_COBALT_INSTANCES

    # Empty instance tuple disables cobalt without any network call.
    assert asyncio.run(resolve_audio_via_cobalt("x", instances=())) is None

    print("cobalt self-check OK")
