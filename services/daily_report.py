"""
services/daily_report.py — yesterday at a glance, sent to the admin at 09:00.

One message (Tashkent calendar day): users, downloads by platform, failures
and their top reasons, Shazam recognitions, and the server / YouTube health.
Also available on demand with /report (handlers/admin.py).

Pure read-only queries; the day boundaries are Tashkent midnight converted to
UTC (the database stores timezone-aware UTC).
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from datetime import datetime, timedelta, timezone
from importlib import metadata
from typing import Any, Optional

from sqlalchemy import func, select

from config import settings
from database import AsyncSessionLocal, crud
from database.models import Download, History, User
from middlewares.i18n import resolve_language, translator

logger = logging.getLogger(__name__)

TASHKENT = timezone(timedelta(hours=5))
REPORT_HOUR = 9
_STATE_KEY = "daily_report_last_day"


def _day_bounds(day: datetime) -> tuple[datetime, datetime]:
    """[start, end) of the Tashkent calendar day `day`, in UTC."""
    start = day.astimezone(TASHKENT).replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc), (start + timedelta(days=1)).astimezone(timezone.utc)


async def _scalar(session: Any, query: Any) -> int:
    return int((await session.execute(query)).scalar_one() or 0)


async def collect(day: datetime) -> dict[str, Any]:
    """All numbers for the Tashkent day containing `day`."""
    start, end = _day_bounds(day)
    prev_start, _prev_end = _day_bounds(day - timedelta(days=1))
    in_day = (Download.created_at >= start, Download.created_at < end)
    async with AsyncSessionLocal() as s:
        humans = User.is_bot.is_(False)
        data: dict[str, Any] = {
            "users_total": await _scalar(s, select(func.count(User.user_id)).where(humans)),
            "users_new": await _scalar(s, select(func.count(User.user_id)).where(
                humans, User.created_at >= start, User.created_at < end)),
            "users_blocked": await _scalar(s, select(func.count(User.user_id)).where(
                humans, User.is_blocked == 1)),
            "dl_total": await _scalar(s, select(func.count(Download.id)).where(*in_day)),
            "dl_done": await _scalar(s, select(func.count(Download.id)).where(
                *in_day, Download.status == "done")),
            "dl_failed": await _scalar(s, select(func.count(Download.id)).where(
                *in_day, Download.status == "failed")),
            "dl_prev": await _scalar(s, select(func.count(Download.id)).where(
                Download.created_at >= prev_start, Download.created_at < start)),
            "recognized": await _scalar(s, select(func.count(History.id)).where(
                History.created_at >= start, History.created_at < end)),
        }
        # People who did something: downloaded or recognized a song.
        dl_users = select(Download.user_id).where(*in_day)
        rec_users = select(History.user_id).where(
            History.created_at >= start, History.created_at < end)
        data["users_active"] = await _scalar(
            s, select(func.count()).select_from(dl_users.union(rec_users).subquery()))
        rows = await s.execute(
            select(Download.platform, func.count(Download.id))
            .where(*in_day).group_by(Download.platform)
            .order_by(func.count(Download.id).desc()).limit(6))
        data["platforms"] = [(p or "other", int(n)) for p, n in rows]
        rows = await s.execute(
            select(Download.content_type, func.count(Download.id))
            .where(*in_day).group_by(Download.content_type))
        data["kinds"] = {k or "video": int(n) for k, n in rows}
        rows = await s.execute(
            select(func.substr(Download.error, 1, 70), func.count(Download.id))
            .where(*in_day, Download.status == "failed", Download.error.is_not(None))
            .group_by(func.substr(Download.error, 1, 70))
            .order_by(func.count(Download.id).desc()).limit(3))
        data["errors"] = [(str(e).strip(), int(n)) for e, n in rows if e]
        data["yt_alert"] = await crud.get_state(s, "yt_alert") or ""
        data["yt_probe"] = await crud.get_state(s, "yt_probe_last") or ""
    data["day"] = start.astimezone(TASHKENT).strftime("%d.%m.%Y")
    return data


def _system() -> dict[str, str]:
    """Server facts (best effort, Linux /proc)."""
    out = {"ytdlp": "?", "disk": "?", "ram": "?", "bot_ram": "?", "cookies": "?"}
    try:
        out["ytdlp"] = metadata.version("yt-dlp")
    except metadata.PackageNotFoundError:
        pass
    try:
        usage = shutil.disk_usage(settings.download_path)
        out["disk"] = f"{usage.free / 1e9:.1f} GB"
    except OSError:
        pass
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            info = {k: v for k, v in (line.split(":", 1) for line in fh)}
        out["ram"] = f"{int(info['MemAvailable'].split()[0]) // 1024} MB"
        with open(f"/proc/{os.getpid()}/status", encoding="ascii") as fh:
            rss = next(line for line in fh if line.startswith("VmRSS"))
        out["bot_ram"] = f"{int(rss.split()[1]) // 1024} MB"
    except (OSError, KeyError, StopIteration, ValueError):
        pass
    try:
        from services.health import cookie_status

        status = cookie_status()
        if status.days_left is not None:
            out["cookies"] = str(int(status.days_left))
    except Exception:  # noqa: BLE001 - optional line
        pass
    return out


def render(data: dict[str, Any], language: str) -> str:
    t = lambda key, **kw: translator.t(language, key, **kw)  # noqa: E731
    lines = [t("report_title", day=data["day"]), ""]

    lines.append(t("report_users", total=data["users_total"], new=data["users_new"],
                   active=data["users_active"], blocked=data["users_blocked"]))
    lines.append("")

    prev = data["dl_prev"]
    if prev:
        change = round((data["dl_total"] - prev) * 100 / prev)
        trend = f" ({'+' if change >= 0 else ''}{change}%)"
    else:
        trend = ""
    rate = round(data["dl_done"] * 100 / data["dl_total"]) if data["dl_total"] else 100
    lines.append(t("report_downloads", total=data["dl_total"], trend=trend,
                   done=data["dl_done"], failed=data["dl_failed"], rate=rate,
                   audio=data["kinds"].get("audio", 0),
                   video=data["kinds"].get("video", 0) + data["kinds"].get("image", 0)))
    if data["platforms"]:
        lines.append("   " + " · ".join(f"{p} {n}" for p, n in data["platforms"]))
    if data["errors"]:
        lines.append(t("report_errors"))
        lines.extend(f"   {n}× {e}" for e, n in data["errors"])
    lines.append("")
    lines.append(t("report_recognized", count=data["recognized"]))
    lines.append("")

    system = _system()
    kind = data["yt_alert"].partition(":")[2]
    probe = data["yt_probe"]
    age = (time.time() - int(probe)) / 3600 if probe.isdigit() else None
    if kind in ("signin", "probe", "nologin"):
        youtube = t("report_yt_bad")
    elif age is not None and age < 25:
        youtube = t("report_yt_ok", hours=int(age))
    else:
        youtube = t("report_yt_unknown")
    lines.append(t("report_system", youtube=youtube, ytdlp=system["ytdlp"],
                   cookies=system["cookies"], ram=system["ram"],
                   bot_ram=system["bot_ram"], disk=system["disk"]))
    return "\n".join(lines)


async def build_report(day: Optional[datetime] = None, language: Optional[str] = None) -> str:
    """Report text for the Tashkent day of `day` (default: yesterday)."""
    day = day or (datetime.now(TASHKENT) - timedelta(days=1))
    language = language or await resolve_language(settings.admin_id)
    return render(await collect(day), language)


async def send_report(bot: Any, chat_id: Optional[int] = None,
                      day: Optional[datetime] = None) -> None:
    chat_id = chat_id or settings.admin_id
    text = await build_report(day, await resolve_language(chat_id))
    await bot.send_message(chat_id, text, parse_mode=None)


def _seconds_until(now: datetime) -> float:
    slot = now.replace(hour=REPORT_HOUR, minute=0, second=0, microsecond=0)
    if slot <= now:
        slot += timedelta(days=1)
    return max(60.0, (slot - now).total_seconds())


async def report_worker(bot: Any) -> None:
    """Background loop: yesterday's report once a day at/after 09:00 Tashkent."""
    if settings.admin_id <= 0:
        return
    logger.info("Daily report worker started (%02d:00 Tashkent -> admin)", REPORT_HOUR)
    while True:
        try:
            now = datetime.now(TASHKENT)
            today = now.strftime("%Y-%m-%d")
            if now.hour >= REPORT_HOUR:
                async with AsyncSessionLocal() as session:
                    last = await crud.get_state(session, _STATE_KEY)
                if last != today:
                    await send_report(bot)
                    async with AsyncSessionLocal() as session:
                        await crud.set_state(session, _STATE_KEY, today)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - never kill the worker
            logger.exception("Daily report failed; retrying in 1 hour")
            await asyncio.sleep(3600)
            continue
        await asyncio.sleep(_seconds_until(datetime.now(TASHKENT)))


__all__ = ["report_worker", "send_report", "build_report", "collect", "render"]
