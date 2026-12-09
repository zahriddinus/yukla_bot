"""
services/weekly.py — the Monday "🔥 Top of the week" broadcast.

Every Monday at 10:00 Tashkent time (UTC+5) the weekly chart is sent to
everyone who pressed "🔔 Har hafta olish" under /top. The ISO week that was
last sent is stored in the bot_state table, so a restart never sends twice
and a bot that was offline at 10:00 catches up as soon as it starts.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter

from database import AsyncSessionLocal, crud
from middlewares.i18n import resolve_language, translator

logger = logging.getLogger(__name__)

TASHKENT = timezone(timedelta(hours=5))
SEND_WEEKDAY = 0      # Monday
SEND_HOUR = 10        # 10:00 local time
_STATE_KEY = "weekly_chart_last_week"
_SEND_DELAY = 0.05    # ~20 msg/s, under Telegram's 30 msg/s limit
_CATCH_UP = timedelta(hours=24)


def _week_id(now: datetime) -> str:
    year, week, _day = now.isocalendar()
    return f"{year}-W{week:02d}"


def _this_weeks_slot(now: datetime) -> datetime:
    """This week's Monday 10:00 (local)."""
    monday = (now - timedelta(days=now.weekday())).replace(
        hour=SEND_HOUR, minute=0, second=0, microsecond=0
    )
    return monday + timedelta(days=SEND_WEEKDAY)


def seconds_until_next_check(now: datetime) -> float:
    """Sleep until this week's slot (if still ahead) or next week's."""
    slot = _this_weeks_slot(now)
    if slot <= now:
        slot += timedelta(days=7)
    return max(60.0, (slot - now).total_seconds())


async def send_weekly_chart(bot: Any) -> int:
    """Send the chart to every subscriber; returns how many received it."""
    # Local import: handlers import services; avoid a cycle at import time.
    from handlers.menu_commands import build_chart

    async with AsyncSessionLocal() as session:
        top = await crud.top_audio(session, days=7, limit=10)
        subscribers = await crud.chart_subscriber_ids(session)
    if not top or not subscribers:
        logger.info("Weekly chart: nothing to send (top=%d, subs=%d)", len(top), len(subscribers))
        return 0

    items = [(u, t) for u, t, _n in top]
    counts = [n for _u, _t, n in top]
    rendered: dict[str, tuple[str, Any]] = {}  # one render per language
    sent = 0
    for user_id in subscribers:
        lang = await resolve_language(user_id)
        if lang not in rendered:
            def _(key: str, **kw: Any) -> str:
                return translator.t(lang, key, **kw)
            rendered[lang] = await build_chart(_, _("weekly_chart_title"), items, counts=counts)
        text, markup = rendered[lang]
        for _attempt in range(2):
            try:
                await bot.send_message(user_id, text, reply_markup=markup, disable_web_page_preview=True)
                sent += 1
                break
            except TelegramRetryAfter as exc:
                await asyncio.sleep(exc.retry_after + 1)
            except TelegramForbiddenError:
                async with AsyncSessionLocal() as session:
                    await crud.set_user_blocked(session, user_id, True)
                    await crud.unsubscribe_chart(session, user_id)
                break
            except Exception:  # noqa: BLE001 - one bad chat must not stop the rest
                logger.debug("Weekly chart to %s failed", user_id, exc_info=True)
                break
        await asyncio.sleep(_SEND_DELAY)
    logger.info("Weekly chart sent to %d/%d subscribers", sent, len(subscribers))
    return sent


async def weekly_chart_worker(bot: Any) -> None:
    """Background loop: send once per ISO week, at/after Monday 10:00."""
    logger.info("Weekly chart worker started (Mon %02d:00 Tashkent)", SEND_HOUR)
    while True:
        try:
            now = datetime.now(TASHKENT)
            week = _week_id(now)
            slot = _this_weeks_slot(now)
            if now >= slot:
                async with AsyncSessionLocal() as session:
                    last = await crud.get_state(session, _STATE_KEY)
                if last != week:
                    # Mark first: a crash mid-broadcast must not re-send to
                    # the users who already got it.
                    async with AsyncSessionLocal() as session:
                        await crud.set_state(session, _STATE_KEY, week)
                    # Catch up only on the same day; a bot started on
                    # Wednesday waits for next Monday instead of surprising
                    # people mid-week.
                    if now - slot <= _CATCH_UP:
                        await send_weekly_chart(bot)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - never kill the worker
            logger.exception("Weekly chart worker error")
        await asyncio.sleep(seconds_until_next_check(datetime.now(TASHKENT)))


__all__ = ["weekly_chart_worker", "send_weekly_chart", "seconds_until_next_check"]
