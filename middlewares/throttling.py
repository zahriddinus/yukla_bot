"""
middlewares/throttling.py — anti-spam (rate limiting) middleware.

Keeps the last update timestamp per user; updates arriving faster
than `THROTTLE_SECONDS` are silently dropped (except admin actions
and language-selection buttons, which must always work).
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, TelegramObject

from config import settings

logger = logging.getLogger(__name__)


class ThrottlingMiddleware(BaseMiddleware):
    """
    Per-user rate limiter.

    Registered as a *message/callback* middleware, so it only touches
    updates that would otherwise reach a handler.
    """

    MAX_ENTRIES = 500  # keep memory bounded; entries older than throttle window are evicted

    def __init__(self, throttle_seconds: float | None = None) -> None:
        """Use the value from .env when no explicit delay is given."""
        self._delay = throttle_seconds if throttle_seconds is not None else settings.throttle_seconds
        # user_id -> last accepted update time, using OrderedDict for LRU eviction
        self._last: OrderedDict[int, float] = OrderedDict()

    def _allowed(self, user_id: int) -> bool:
        """Check (and record) whether the user may proceed right now."""
        now = time.monotonic()
        # Remove stale entries first (entries older than throttle window)
        cutoff = now - max(self._delay * 2, 60)
        stale_keys = [uid for uid, ts in self._last.items() if ts < cutoff]
        for uid in stale_keys:
            self._last.pop(uid, None)

        previous = self._last.get(user_id, 0.0)
        if now - previous < self._delay:
            # Still throttled, but ensure we don't grow unbounded
            if len(self._last) > self.MAX_ENTRIES:
                # Evict oldest entries until we're under limit
                evict_count = len(self._last) - self.MAX_ENTRIES // 2
                for _ in range(evict_count):
                    self._last.popitem(last=False)
            return False
        self._last[user_id] = now
        # Keep size bounded: evict oldest if over max
        if len(self._last) > self.MAX_ENTRIES:
            # Remove oldest quarter of entries
            evict_count = len(self._last) - self.MAX_ENTRIES // 2
            for _ in range(evict_count):
                self._last.popitem(last=False)
        return True

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        """Drop too-frequent updates; everything else goes to the handler."""
        user = getattr(event, "from_user", None)
        if user is None:
            # Channel posts / anonymous admins — allow
            return await handler(event, data)

        # The bot owner (admin) is never rate limited
        if user.id == settings.admin_id:
            return await handler(event, data)

        # Language buttons must never be dropped (used directly after /start)
        if isinstance(event, CallbackQuery) and event.data and event.data.startswith("lang:"):
            return await handler(event, data)

        if not self._allowed(user.id):
            logger.debug("Throttled update from user %s", user.id)
            # Answer callbacks so the button does not spin forever
            if isinstance(event, CallbackQuery):
                try:
                    await event.answer("⏳", show_alert=False)
                except Exception:  # noqa: BLE001 - best effort
                    pass
            return None  # drop the update

        return await handler(event, data)


__all__ = ["ThrottlingMiddleware"]
