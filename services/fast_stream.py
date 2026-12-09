"""
services/fast_stream.py — direct audio stream resolution via Piped / Invidious.
Optimized for parallel queries and dead-instance caching.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import aiohttp

from services import cobalt

from config import settings, DEFAULT_PIPED_INSTANCES, DEFAULT_INVIDIOUS_INSTANCES

logger = logging.getLogger(__name__)

_DIRECT_TTL = 4 * 3600
_DIRECT_MAXSIZE = 128

# Direct-audio cache: video_id -> (monotonic timestamp, DirectAudio).
# Bounded (LRU-style, insertion ordered) so it cannot grow without limit.
_direct_cache: "OrderedDict[str, tuple[float, DirectAudio]]" = OrderedDict()


def _cache_direct(video_id: str, direct: "DirectAudio") -> None:
    """Store a resolved stream, evicting the oldest entries past the cap."""
    _direct_cache.pop(video_id, None)
    _direct_cache[video_id] = (time.monotonic(), direct)
    while len(_direct_cache) > _DIRECT_MAXSIZE:
        _direct_cache.popitem(last=False)


_MAX_BITRATE = 160
_MIME_SUFFIX = {"audio/mp4": ".m4a", "audio/webm": ".webm", "audio/mpeg": ".mp3"}

# OPTIMIZATION: dead instance cache
_dead_instances: dict[str, float] = {}
_DEAD_TTL = 600  # 10 minutes

__all__ = [
    "DirectAudio", "resolve_audio_stream", "resolve_audio_stream_via_cobalt", "download_direct_audio"
]

@dataclass
class DirectAudio:
    url: str
    mime_type: str
    bitrate: int
    title: str
    duration: int
    source: str

def _is_dead(instance: str) -> bool:
    ts = _dead_instances.get(instance)
    if ts and time.monotonic() - ts < _DEAD_TTL:
        return True
    if ts:
        _dead_instances.pop(instance, None)
    return False

def _mark_dead(instance: str) -> None:
    _dead_instances[instance] = time.monotonic()

def _pick_stream(streams: Optional[list[dict[str, Any]]], mime_key: str) -> Optional[tuple[str, str, int]]:
    candidates: list[tuple[str, str, int]] = []
    for s in streams or []:
        if not isinstance(s, dict):
            continue
        url = s.get("url")
        mime = (s.get(mime_key) or "").lower()
        if not url or not mime.startswith("audio"):
            continue
        try:
            raw = float(s.get("bitrate") or 0)
        except (TypeError, ValueError):
            raw = 0.0
        kbps = int(raw / 1000) if raw > 1000 else int(raw)
        candidates.append((url, mime, kbps))
    if not candidates:
        return None

    def rank(item: tuple[str, str, int]) -> tuple[bool, bool, int]:
        _, mime, kbps = item
        return (kbps <= _MAX_BITRATE, "mp4" in mime, kbps)

    return max(candidates, key=rank)

def _target_path(out_path: Path, mime_type: str) -> Path:
    base = (mime_type or "").split(";")[0].strip().lower()
    suffix = _MIME_SUFFIX.get(base)
    if suffix and out_path.suffix.lower() != suffix:
        return out_path.with_suffix(suffix)
    return out_path

async def _try_instance(session: aiohttp.ClientSession, instance: str, video_id: str, endpoint: str, source: str) -> Optional[DirectAudio]:
    if _is_dead(instance):
        return None

    label = source.capitalize()
    started = time.monotonic()
    try:
        async with session.get(endpoint) as resp:
            if resp.status != 200:
                _mark_dead(instance)
                return None
            data = await resp.json(content_type=None)
    except Exception:
        _mark_dead(instance)
        return None

    try:
        if source == "piped":
            picked = _pick_stream(data.get("audioStreams"), "mimeType")
            duration = data.get("duration")
        else:
            picked = _pick_stream(data.get("adaptiveFormats"), "type")
            duration = data.get("lengthSeconds")
        if not picked:
            return None
        url, mime, kbps = picked
        direct = DirectAudio(
            url=url, mime_type=mime, bitrate=kbps,
            title=(data.get("title") or "").strip(),
            duration=int(duration or 0), source=f"{source}:{instance}",
        )
    except Exception:
        return None

    logger.info("Fast stream resolved via %s (bitrate=%d, %d ms)", instance, kbps, (time.monotonic() - started) * 1000)
    return direct

async def resolve_audio_stream_via_cobalt(
    youtube_url: str,
    instances: Optional[tuple[str, ...]] = None,
    timeout_per_instance: float = 3.0,
) -> Optional[DirectAudio]:
    res = await cobalt.resolve_audio_via_cobalt(youtube_url, instances, timeout_per_instance)
    if res is None:
        return None
    return DirectAudio(
        url=res.url, mime_type="audio/mpeg", bitrate=64,
        title=res.title, duration=0, source=res.source,
    )

async def resolve_audio_stream(
    video_id: str,
    timeout_per_instance: float = 3.0,
    *,
    piped: Optional[tuple[str, ...]] = None,
    invidious: Optional[tuple[str, ...]] = None,
    youtube_url: Optional[str] = None,
    cobalt_instances: Optional[tuple[str, ...]] = None,
) -> Optional[DirectAudio]:
    if not video_id:
        return None

    cached = _direct_cache.get(video_id)
    if cached is not None:
        ts, direct = cached
        if time.monotonic() - ts < _DIRECT_TTL:
            return direct
        _direct_cache.pop(video_id, None)

    # Cobalt
    if youtube_url:
        cobalt_list = cobalt.DEFAULT_COBALT_INSTANCES if cobalt_instances is None else cobalt_instances
        if cobalt_list:
            try:
                direct = await resolve_audio_stream_via_cobalt(youtube_url, cobalt_list, timeout_per_instance)
            except Exception:
                direct = None
            if direct is not None:
                _cache_direct(video_id, direct)
                return direct

    # Piped / Invidious Parallel
    if piped is None: piped = DEFAULT_PIPED_INSTANCES
    if invidious is None: invidious = DEFAULT_INVIDIOUS_INSTANCES
    
    chain = (
        [(i, f"{i}/streams/{video_id}", "piped") for i in piped]
        + [(i, f"{i}/api/v1/videos/{video_id}", "invidious") for i in invidious]
    )
    
    active_chain = [c for c in chain if not _is_dead(c[0])]
    if not active_chain:
        return None

    timeout = aiohttp.ClientTimeout(total=timeout_per_instance)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        tasks = [asyncio.create_task(_try_instance(session, inst, video_id, ep, src)) for inst, ep, src in active_chain]
        if not tasks:
            return None
            
        try:
            for future in asyncio.as_completed(tasks):
                try:
                    direct = await future
                    if direct is not None:
                        for t in tasks:
                            if not t.done():
                                t.cancel()
                        _cache_direct(video_id, direct)
                        return direct
                except Exception:
                    continue
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
                    
    return None

async def download_direct_audio(
    direct: DirectAudio,
    out_path: Path,
    timeout_total: float = 120.0,
    *,
    max_bytes: int = 0,
) -> Path:
    out_path = _target_path(out_path, direct.mime_type)
    tmp = Path(str(out_path) + ".part")
    timeout = aiohttp.ClientTimeout(total=timeout_total)
    total = 0
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(direct.url) as resp:
                resp.raise_for_status()
                if max_bytes:
                    length = int(resp.headers.get("Content-Length") or 0)
                    if length and length > max_bytes:
                        raise ValueError(f"stream too large: {length} bytes")
                with open(tmp, "wb") as fh:
                    async for chunk in resp.content.iter_chunked(64 * 1024):
                        total += len(chunk)
                        if max_bytes and total > max_bytes:
                            raise ValueError("stream exceeds max size")
                        fh.write(chunk)
        tmp.replace(out_path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return out_path