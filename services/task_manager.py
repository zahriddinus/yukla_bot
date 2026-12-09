"""
services/task_manager.py — background task orchestration (FIX 2 / FIX 7).

Heavy work (yt-dlp download, ffmpeg merge, Shazam, file upload) must NOT run
inside an aiogram update handler. While a handler awaits, aiogram keeps that
update "in flight" and the event loop stalls for everyone else — the logs
showed updates taking up to 5 minutes:

    Update id=98151745 is handled. Duration 316458 ms

Instead, handlers acknowledge immediately, spawn a background task through
`spawn()` and return. This module centralises the pieces that all those
background tasks need:

  * `spawn(coro)`            — fire-and-forget task kept strongly referenced
                               (so it is not garbage collected mid-flight).
  * `user_download_gate(uid)`— per-user concurrency limit (FIX 7): at most
                               `MAX_PER_USER` downloads run per user at once.
  * `check_rate_limit(uid)`  — per-user sliding window (FIX 7): at most
                               `RATE_MAX` downloads per `RATE_WINDOW` seconds.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import defaultdict, deque
from typing import Any, AsyncIterator, Awaitable, Deque, Dict

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Tunables
# --------------------------------------------------------------------------- #
MAX_PER_USER = 1          # FIX 7: parallel downloads per single user
                          # REDUCED 2 -> 1: the slow server cannot handle
                          # parallel uploads; serialize them for now.
RATE_MAX = 10             # FIX 7: downloads allowed ...
RATE_WINDOW = 300         # ... per this many seconds (5 minutes)

# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #
# Strong references to running background tasks (prevents GC while running).
_background_tasks: set[asyncio.Task] = set()

# user_id -> per-user semaphore (created lazily)
_user_sems: Dict[int, asyncio.Semaphore] = {}
# user_id -> timestamps of recent downloads (sliding window)
_user_windows: Dict[int, Deque[float]] = defaultdict(deque)


def _on_task_done(task: asyncio.Task) -> None:
    """Remove the task from the running set and log exceptions."""
    _background_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("Background task failed: %r", exc, exc_info=exc)


def spawn(coro: Awaitable[Any]) -> asyncio.Task:
    """
    Schedule `coro` as a fire-and-forget background task.
    """
    task = asyncio.ensure_future(coro)
    _background_tasks.add(task)
    task.add_done_callback(_on_task_done)
    return task


def _user_sem(user_id: int) -> asyncio.Semaphore:
    """Return (creating on first use) the per-user semaphore."""
    sem = _user_sems.get(user_id)
    if sem is None:
        sem = asyncio.Semaphore(MAX_PER_USER)
        _user_sems[user_id] = sem
    return sem


@contextlib.asynccontextmanager
async def user_download_gate(user_id: int) -> AsyncIterator[None]:
    """
    Per-user concurrency gate (FIX 7).

    Usage:
        async with user_download_gate(user_id):
            await heavy_download()

    A single user may run at most `MAX_PER_USER` downloads at the same time;
    additional tasks wait for a slot instead of spamming the queue.
    """
    sem = _user_sem(user_id)
    async with sem:
        yield


def check_rate_limit(user_id: int) -> bool:
    """
    Sliding-window rate limit (FIX 7).

    Returns True when the user is still within the limit (and records the
    attempt), False when the limit has been exceeded.
    """
    if user_id <= 0:
        # Anonymous / group-sent links are not rate limited per user.
        return True
    now = time.monotonic()
    window = _user_windows[user_id]
    # Drop timestamps that fell out of the window.
    while window and now - window[0] > RATE_WINDOW:
        window.popleft()
    if len(window) >= RATE_MAX:
        return False
    window.append(now)
    # Keep the dict from growing forever.
    if len(_user_windows) > 10_000:
        _prune_windows(now)
    return True


def _prune_windows(now: float) -> None:
    """Drop per-user windows that are empty / fully expired."""
    for uid in list(_user_windows.keys()):
        window = _user_windows[uid]
        while window and now - window[0] > RATE_WINDOW:
            window.popleft()
        if not window:
            _user_windows.pop(uid, None)


def active_task_count() -> int:
    """Number of background tasks currently scheduled (diagnostics)."""
    return len(_background_tasks)


__all__ = [
    "spawn",
    "user_download_gate",
    "check_rate_limit",
    "active_task_count",
    "MAX_PER_USER",
    "RATE_MAX",
    "RATE_WINDOW",
]
