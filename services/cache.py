"""
services/cache.py — Unified Redis and In-Memory fallback cache with TTL.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Optional

from config import settings

logger = logging.getLogger(__name__)

# In-memory fallback cache store: key -> (encoded_value, expiry_timestamp)
_memory_cache: dict[str, tuple[Any, float]] = {}
_memory_lock = asyncio.Lock()

# JSON payloads stored in Redis/in-memory are prefixed with this marker so
# `cache_get` always knows whether to `json.loads()` or return the raw value.
# Plain strings/bytes are stored WITHOUT the marker, so a value that happens
# to start with the marker can only ever be a JSON-encoded structure.
_JSON_PREFIX = "j:"

# Try importing redis
_redis_client = None
_redis_initialized = False


def _encode(value: Any) -> Any:
    """Serialize `value` before storing.

    * None is handled by the caller (`cache_set` deletes the key).
    * tuples become lists (JSON has no tuples).
    * strings / bytes are stored raw (no marker) so `cache_get` returns them
      unchanged — except strings that *already* start with the "j:" marker,
      which are JSON-escaped and marked so `_decode` cannot misinterpret them.
    * everything else (dict/list/int/float/bool) is json.dumps'd with the
      "j:" marker so cache_get can decode it unambiguously.
    """
    if isinstance(value, str):
        if value.startswith(_JSON_PREFIX):
            return _JSON_PREFIX + json.dumps(value)
        return value
    if isinstance(value, bytes):
        return value
    if isinstance(value, tuple):
        value = list(value)
    return _JSON_PREFIX + json.dumps(value, ensure_ascii=False)


def _decode(payload: Any) -> Any:
    """Inverse of `_encode`: json.loads marked payloads, return others raw."""
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, str) and payload.startswith(_JSON_PREFIX):
        try:
            return json.loads(payload[len(_JSON_PREFIX):])
        except (ValueError, TypeError):  # pragma: no cover - defensive
            logger.debug("Cache payload failed to decode", exc_info=True)
            return payload
    return payload


async def _get_redis() -> Any:
    global _redis_client, _redis_initialized
    if _redis_initialized:
        return _redis_client

    _redis_initialized = True
    if not settings.redis_url:
        return None

    try:
        import redis.asyncio as redis_ai
        client = redis_ai.from_url(settings.redis_url, decode_responses=True)
        await client.ping()
        _redis_client = client
        logger.info("Connected to Redis cache at %s", settings.redis_url)
    except Exception as exc:
        logger.warning("Failed to connect to Redis (%s), falling back to in-memory cache", exc)
        _redis_client = None

    return _redis_client


async def cache_set(key: str, value: Any, ttl: int = 600) -> None:
    """Set a key-value in Redis or in-memory cache with TTL in seconds.

    `value=None` DELETES the key (used by token "pop" helpers).
    """
    redis = await _get_redis()

    if value is None:
        if redis:
            try:
                await redis.delete(key)
            except Exception:
                logger.exception("Redis delete failed for %s", key)
        async with _memory_lock:
            _memory_cache.pop(key, None)
        return

    payload = _encode(value)
    if redis:
        try:
            await redis.set(key, payload, ex=ttl)
            return
        except Exception:
            logger.exception("Redis set failed for %s", key)

    # In-memory fallback (same encoded payload as Redis, so decoding is shared)
    async with _memory_lock:
        expiry = time.time() + ttl
        _memory_cache[key] = (payload, expiry)


async def cache_get(key: str, as_json: bool = False) -> Optional[Any]:
    """Get a value by key from Redis or in-memory cache.

    Returns the decoded object: strings/bytes are returned as-is, JSON
    payloads are json.loads'd. `as_json` is kept for backward compatibility
    (callers pass it for structured values); the marker in the payload is
    what actually decides whether to decode.
    """
    redis = await _get_redis()
    if redis:
        try:
            val = await redis.get(key)
            if val is None:
                return None
            return _decode(val)
        except Exception:
            logger.exception("Redis get failed for %s", key)

    # In-memory fallback
    async with _memory_lock:
        item = _memory_cache.get(key)
        if not item:
            return None
        payload, expiry = item
        if time.time() > expiry:
            _memory_cache.pop(key, None)
            return None
        return _decode(payload)


async def cache_delete(key: str) -> None:
    """Delete a key from cache."""
    redis = await _get_redis()
    if redis:
        try:
            await redis.delete(key)
        except Exception:
            pass

    async with _memory_lock:
        _memory_cache.pop(key, None)


async def cache_pop(key: str) -> Optional[Any]:
    """Atomically read and delete a key (single-consumer tokens).

    Used for one-shot tokens (e.g. the YouTube Video/Audio choice) so two
    concurrent taps can never both read the same token before it is removed.
    With Redis this uses GETDEL when available; the in-memory fallback reads
    and deletes under the same lock.
    """
    redis = await _get_redis()
    if redis:
        try:
            getdel = getattr(redis, "getdel", None)
            if getdel is not None:
                val = await getdel(key)
            else:  # pragma: no cover - older redis-py without GETDEL
                val = await redis.get(key)
                await redis.delete(key)
            if val is None:
                return None
            return _decode(val)
        except Exception:
            logger.exception("Redis pop failed for %s", key)

    # In-memory fallback: read + delete inside one lock acquisition.
    async with _memory_lock:
        item = _memory_cache.pop(key, None)
        if not item:
            return None
        payload, expiry = item
        if time.time() > expiry:
            return None
        return _decode(payload)


# --------------------------------------------------------------------------- #
# Self-check (run: python -m services.cache)
# --------------------------------------------------------------------------- #
if __name__ == "__main__":  # pragma: no cover - manual smoke test
    async def _run() -> None:
        await cache_delete("a2t")
        for value, expected in (
            ("hello", "hello"),
            (42, 42),
            ([1, 2, 3], [1, 2, 3]),
            ({"a": 1}, {"a": 1}),
            (("url", "title"), ["url", "title"]),   # tuple → list on read
        ):
            await cache_set("a2t", value, ttl=5)
            got = await cache_get("a2t", as_json=True)
            assert got == expected, f"{value!r} -> {got!r}"

        # None must delete, not store the string "None"
        await cache_set("a2t", None, ttl=1)
        got = await cache_get("a2t", as_json=True)
        assert got is None, f"None delete failed, got {got!r}"

        # Plain string set without as_json must come back unchanged.
        await cache_set("a2t", "raw", ttl=5)
        assert await cache_get("a2t") == "raw"

        await cache_delete("a2t")
        print("cache round-trip self-check OK")

    asyncio.run(_run())
