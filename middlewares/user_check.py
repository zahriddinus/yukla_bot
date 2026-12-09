"""
middlewares/user_check.py — registers users and blocks banned ones.

Runs before every message / callback:
  1. creates or updates the user row in the database,
  2. stops processing when the user is banned.
"""

from __future__ import annotations

import html
import logging
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, Tuple

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

from config import settings
from database import AsyncSessionLocal
from database import crud
from database.models import User
from services.task_manager import spawn

logger = logging.getLogger(__name__)

# user_id -> (User, last_db_sync_monotonic)
_user_cache: Dict[int, Tuple[User, float]] = {}
_CACHE_TTL = 30.0
_CACHE_MAX = 10_000


def _remember_user(user_id: int, db_user: User, now: float) -> None:
    """Cache a user, evicting expired then oldest entries past the cap."""
    _user_cache[user_id] = (db_user, now)
    if len(_user_cache) <= _CACHE_MAX:
        return
    # Drop expired entries first.
    cutoff = now - _CACHE_TTL
    for uid in [u for u, (_, ts) in _user_cache.items() if ts < cutoff]:
        _user_cache.pop(uid, None)
    # If still over the cap, evict the oldest entries.
    if len(_user_cache) > _CACHE_MAX:
        for uid in sorted(_user_cache, key=lambda u: _user_cache[u][1])[
            : max(0, len(_user_cache) - _CACHE_MAX)
        ]:
            _user_cache.pop(uid, None)


async def _notify_admin_new_user(bot: Any, db_user: User, tg_user: Any) -> None:
    """
    Fire-and-forget admin notification for a brand-new user (Problem 2).

    User-controlled fields are HTML-escaped; any delivery error is logged and
    swallowed so it can never break the update pipeline.
    """
    if not settings.admin_id:
        return
    safe_name = html.escape(db_user.full_name or tg_user.full_name or "N/A")
    handle = f"@{tg_user.username}" if tg_user.username else "(no username)"
    language = html.escape(
        getattr(db_user, "language", None) or settings.default_language
    )
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    text = (
        "🆕 <b>Yangi foydalanuvchi</b>\n"
        f"ID: <code>{tg_user.id}</code>\n"
        f"Ism: {safe_name}\n"
        f"Username: {html.escape(handle)}\n"
        f"Til: {language}\n"
        f"Vaqt: {stamp}"
    )
    try:
        await bot.send_message(
            chat_id=settings.admin_id, text=text, parse_mode="HTML"
        )
    except Exception:  # noqa: BLE001 - admin notification must never crash
        logger.exception(
            "Failed to notify admin about new user %s", tg_user.id
        )


class UserCheckMiddleware(BaseMiddleware):
    """
    Database-aware middleware: registration + ban check.
    Puts the loaded `User` object into handler data as `db_user`.
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        """Register the sender, check the ban, then continue."""
        user = getattr(event, "from_user", None)
        if user is None or user.is_bot:
            # Anonymous admins / channel posts are not registered
            return await handler(event, data)

        try:
            now = time.monotonic()
            cached = _user_cache.get(user.id)
            is_new = False
            if cached is not None and now - cached[1] < _CACHE_TTL:
                db_user = cached[0]
            else:
                async with AsyncSessionLocal() as session:
                    db_user, is_new = await crud.get_or_create_user(
                        session,
                        user_id=user.id,
                        username=user.username,
                        full_name=user.full_name,
                        is_bot=bool(user.is_bot),
                    )
                _remember_user(user.id, db_user, now)

                # Problem 2: notify the admin exactly once, on first signup.
                # Do not notify for the admin's own account.
                if is_new and user.id != settings.admin_id:
                    bot = data.get("bot") or getattr(event, "bot", None)
                    if bot is not None and settings.admin_id:
                        spawn(_notify_admin_new_user(bot, db_user, user))

            banned = bool(db_user.is_banned)
            blocked = bool(db_user.is_blocked)
        except Exception:  # noqa: BLE001 - never break the update pipeline
            logger.exception("User check failed for %s", user.id)
            banned = False
            blocked = False
            db_user = None

        # FIX 4: the user previously blocked the bot — there is no point
        # processing their updates (we cannot reply to them anyway). Drop the
        # update silently so no error is raised for every message.
        if blocked:
            logger.debug("Skipping update from blocked user %s", user.id)
            return None

        if banned:
            logger.info("Blocked banned user %s", user.id)
            # Translate directly — this middleware may run before i18n
            from middlewares.i18n import resolve_language, translator

            language = await resolve_language(user.id)
            text = translator.t(language, "banned")
            if isinstance(event, Message):
                await event.answer(text)
            elif isinstance(event, CallbackQuery):
                try:
                    await event.answer(text, show_alert=True)
                except Exception:  # noqa: BLE001
                    pass
            return None  # stop processing

        data["db_user"] = db_user
        return await handler(event, data)


__all__ = ["UserCheckMiddleware"]
