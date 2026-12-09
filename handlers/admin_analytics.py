"""
handlers/admin_analytics.py — analytics sections of the admin panel.

    📈 admin:act          activity & growth (DAU/WAU/MAU, 7-day chart, languages)
    🏆 admin:top[:days]   most active users, most downloaded media, feature usage
    🔍 admin:find         look a user up (id / @username / name) -> profile
       admin:u:<id>       one user's profile (with ban / unban)
    📁 admin:xlsx         Excel export (summary, users, downloads)
    /user <query>         shortcut for the lookup

Owner only (ADMIN_ID). All numbers come from database/analytics.py.
"""

from __future__ import annotations

import asyncio
import html
import io
import logging
from datetime import datetime
from typing import Any, Callable, Optional

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from database import AsyncSessionLocal, crud
from database import analytics as an
from handlers.admin import is_admin
from utils.telegram import safe_edit, safe_send

logger = logging.getLogger(__name__)

router: Router = Router(name="admin_analytics")

_FLAGS = {"uz": "🇺🇿", "ru": "🇷🇺", "en": "🇬🇧"}
_TYPE_ICONS = {"audio": "🎧", "video": "🎬", "image": "🖼", "photo": "🖼"}
_PLATFORMS = {
    "youtube": "YouTube", "instagram": "Instagram", "tiktok": "TikTok", "snapchat": "Snapchat",
    "likee": "Likee", "pinterest": "Pinterest", "threads": "Threads", "other": "Boshqa",
}
_STATUS_ICONS = {"done": "✅", "failed": "❌", "pending": "⏳"}


class LookupState(StatesGroup):
    waiting_query = State()


def _e(text: Any) -> str:
    return html.escape(str(text or ""))


def _cut(text: str, n: int) -> str:
    text = (text or "").replace("\n", " ").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def _when(value: Optional[datetime]) -> str:
    local = an.to_local(value)
    return local.strftime("%d.%m.%Y %H:%M") if local else "—"


def _pct(part: int, whole: int) -> str:
    return f"{round(100 * part / whole)}%" if whole else "0%"


def _back(_: Callable[..., str], refresh: str) -> list[InlineKeyboardButton]:
    return [
        InlineKeyboardButton(text=_("admin_refresh"), callback_data=refresh),
        InlineKeyboardButton(text=_("back"), callback_data="admin:menu"),
    ]


async def _guard(callback: CallbackQuery, _: Callable[..., str]) -> bool:
    """Answer the callback; False (with an alert) for non-admins."""
    if not is_admin(callback.from_user.id if callback.from_user else None):
        await callback.answer(_("admin_only"), show_alert=True)
        return False
    await callback.answer()
    return True


# --------------------------------------------------------------------------- #
# 📈 Activity
# --------------------------------------------------------------------------- #
def _bar(value: int, top: int, width: int = 10) -> str:
    filled = round(width * value / top) if top else 0
    return "▇" * filled + "░" * (width - filled)


def activity_text(a: an.Activity, _: Callable[..., str]) -> str:
    lines = [
        _("an_act_title"),
        "",
        _("an_act_totals", total=a.total, blocked=a.blocked, banned=a.banned),
        _("an_act_active", d1=a.active[1], d7=a.active[7], d30=a.active[30]),
        _("an_act_new", d1=a.new[1], d7=a.new[7], d30=a.new[30]),
        "",
        _("an_act_chart"),
    ]
    top = max([dl for _d, _u, dl in a.days] + [1])
    for day, users, dls in a.days:
        lines.append(f"<code>{day:%d.%m} {_bar(dls, top)} {users:>3} / {dls:<4}</code>")
    langs = " · ".join(f"{_FLAGS.get(code, '🏳')} {n}" for code, n in a.languages)
    lines += [
        "",
        _("an_act_langs", langs=langs or "—"),
        _("an_act_errors", failed=a.failed_7d, total=a.downloads_7d, pct=_pct(a.failed_7d, a.downloads_7d)),
    ]
    return "\n".join(lines)


@router.callback_query(F.data == "admin:act")
async def cb_activity(callback: CallbackQuery, _: Callable[..., str]) -> None:
    if not await _guard(callback, _):
        return
    async with AsyncSessionLocal() as session:
        a = await an.activity(session)
    await safe_edit(
        callback.message, activity_text(a, _), parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[_back(_, "admin:act")]),
    )


# --------------------------------------------------------------------------- #
# 🏆 Tops
# --------------------------------------------------------------------------- #
_PERIODS = {7: "an_period_7", 30: "an_period_30", 3650: "an_period_all"}


def _top_keyboard(_: Callable[..., str], days: int) -> InlineKeyboardMarkup:
    periods = [
        InlineKeyboardButton(
            text=("• " if d == days else "") + _(key), callback_data=f"admin:top:{d}"
        )
        for d, key in _PERIODS.items()
    ]
    return InlineKeyboardMarkup(inline_keyboard=[periods, _back(_, f"admin:top:{days}")])


async def top_text(days: int, _: Callable[..., str]) -> tuple[str, list[tuple[int, str]]]:
    """Text + [(user_id, label)] for the user buttons."""
    async with AsyncSessionLocal() as session:
        users = await an.top_users(session, days=days, limit=10)
        media = await an.top_media(session, days=days, limit=10)
        usage = await an.feature_usage(session, days=days)

    lines = [_("an_top_title", period=_(_PERIODS[days])), "", _("an_top_users")]
    buttons: list[tuple[int, str]] = []
    for i, (user, n) in enumerate(users, 1):
        handle = f" @{_e(user.username)}" if user.username else ""
        lines.append(f"{i}. {_e(_cut(user.full_name or '', 28))}{handle} — <b>{n}</b>")
        buttons.append((user.user_id, f"{i}. {_cut(user.full_name or user.username or str(user.user_id), 18)}"))
    if not users:
        lines.append(_("an_empty"))

    lines += ["", _("an_top_media")]
    for i, (url, title, platform, n) in enumerate(media, 1):
        label = _e(_cut(title, 42)) if title else f'<a href="{_e(url)}">{_e(_cut(url, 42))}</a>'
        lines.append(f"{i}. {label} · {_PLATFORMS.get(platform, platform)} — <b>{n}</b>")
    if not media:
        lines.append(_("an_empty"))

    types = " · ".join(f"{_TYPE_ICONS.get(t, '▫️')} {n}" for t, n in usage.by_type) or "—"
    plats = " · ".join(f"{_PLATFORMS.get(p, p)} {n}" for p, n in usage.by_platform) or "—"
    lines += [
        "",
        _("an_top_usage"),
        _("an_usage_types", types=types),
        _("an_usage_platforms", platforms=plats),
        _("an_usage_shazam", n=usage.shazam, users=usage.shazam_users),
        _("an_usage_playlist", songs=usage.saved_songs, users=usage.playlist_users, shares=usage.playlist_shares),
        _("an_usage_quiz", points=usage.quiz_points, players=usage.quiz_players),
        _("an_usage_weekly", n=usage.chart_subscribers),
    ]
    return "\n".join(lines), buttons


@router.callback_query(F.data == "admin:top")
@router.callback_query(F.data.startswith("admin:top:"))
async def cb_top(callback: CallbackQuery, _: Callable[..., str]) -> None:
    if not await _guard(callback, _):
        return
    raw = (callback.data or "").rsplit(":", 1)[-1]
    days = int(raw) if raw.isdigit() and int(raw) in _PERIODS else 30
    text, users = await top_text(days, _)
    kb = _top_keyboard(_, days)
    rows = [[InlineKeyboardButton(text=label, callback_data=f"admin:u:{uid}")] for uid, label in users[:5]]
    kb.inline_keyboard[:0] = [rows[i] + rows[i + 1] if i + 1 < len(rows) else rows[i] for i in range(0, len(rows), 2)]
    await safe_edit(
        callback.message, text[:4096], parse_mode="HTML", reply_markup=kb,
        disable_web_page_preview=True,
    )


# --------------------------------------------------------------------------- #
# 🔍 User lookup & profile
# --------------------------------------------------------------------------- #
def profile_text(p: an.Profile, _: Callable[..., str]) -> str:
    u = p.user
    handle = f" (@{_e(u.username)})" if u.username else ""
    if u.is_banned:
        status = _("an_status_banned")
    elif u.is_blocked:
        status = _("an_status_blocked")
    else:
        status = _("an_status_active")
    types = " · ".join(f"{_TYPE_ICONS.get(t, '▫️')} {n}" for t, n in p.by_type) or "—"
    lines = [
        f"👤 <b>{_e(u.full_name or _('unknown_title'))}</b>{handle}",
        f"🆔 <code>{u.user_id}</code> · {_FLAGS.get(u.language or '', '🏳')} {_e(u.language or '?')}",
        _("an_prof_dates", joined=_when(u.created_at), seen=_when(u.last_seen)),
        _("an_prof_status", status=status),
        "",
        _("an_prof_downloads", n=p.downloads, failed=p.downloads_failed, types=types),
    ]
    for when, platform, ctype, st, title in p.recent:
        local = an.to_local(when)
        lines.append(
            f"  {_STATUS_ICONS.get(st, '▫️')} <code>{local:%d.%m %H:%M}</code> "
            f"{_TYPE_ICONS.get(ctype, '▫️')} {_PLATFORMS.get(platform, platform)} · {_e(_cut(title, 38))}"
        )
    lines += ["", _("an_prof_playlist", n=p.saved)]
    lines += [f"  • {_e(_cut(s, 45))}" for s in p.saved_recent]
    lines += [_("an_prof_shazam", n=p.shazam)]
    lines += [f"  • {_e(_cut(s, 45))}" for s in p.shazam_recent]
    lines += [_("an_prof_extra", quiz=p.quiz_points, weekly=_("yes") if p.weekly_chart else _("no"))]
    return "\n".join(lines)[:4096]


def _profile_keyboard(p: an.Profile, _: Callable[..., str]) -> InlineKeyboardMarkup:
    uid = p.user.user_id
    ban = (
        InlineKeyboardButton(text=_("admin_unban"), callback_data=f"admin:uu:{uid}")
        if p.user.is_banned
        else InlineKeyboardButton(text=_("admin_ban"), callback_data=f"admin:ub:{uid}")
    )
    return InlineKeyboardMarkup(inline_keyboard=[
        [ban, InlineKeyboardButton(text=_("admin_refresh"), callback_data=f"admin:u:{uid}")],
        [InlineKeyboardButton(text=_("admin_find_btn"), callback_data="admin:find"),
         InlineKeyboardButton(text=_("back"), callback_data="admin:menu")],
    ])


async def _show_profile(target: Message, user_id: int, _: Callable[..., str], edit: bool) -> None:
    async with AsyncSessionLocal() as session:
        p = await an.user_profile(session, user_id)
    if p is None:
        await safe_send(target, _("an_not_found"))
        return
    kwargs = dict(parse_mode="HTML", reply_markup=_profile_keyboard(p, _), disable_web_page_preview=True)
    if not edit or not await safe_edit(target, profile_text(p, _), **kwargs):
        await safe_send(target, profile_text(p, _), **kwargs)


async def _lookup(message: Message, query: str, _: Callable[..., str]) -> None:
    async with AsyncSessionLocal() as session:
        found = await an.find_users(session, query)
    if not found:
        await message.answer(_("an_not_found"))
        return
    if len(found) == 1:
        await _show_profile(message, found[0].user_id, _, edit=False)
        return
    rows = [
        [InlineKeyboardButton(
            text=_cut(f"{u.full_name or '?'}" + (f" @{u.username}" if u.username else ""), 40),
            callback_data=f"admin:u:{u.user_id}",
        )]
        for u in found
    ]
    await message.answer(_("an_many_found", n=len(found)), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data == "admin:find")
async def cb_find(callback: CallbackQuery, state: FSMContext, _: Callable[..., str]) -> None:
    if not await _guard(callback, _):
        return
    await state.set_state(LookupState.waiting_query)
    await safe_send(callback.message, _("an_find_prompt"))


@router.message(LookupState.waiting_query, F.text)
async def on_lookup_query(message: Message, state: FSMContext, _: Callable[..., str]) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    query = (message.text or "").strip()
    if query.startswith("/"):
        await state.clear()
        return
    await state.clear()
    await _lookup(message, query, _)


@router.message(Command("user"))
async def cmd_user(message: Message, command: CommandObject, _: Callable[..., str]) -> None:
    """/user <id | @username | name> — profile shortcut."""
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    if not command.args:
        await message.answer(_("an_find_prompt"))
        return
    await _lookup(message, command.args, _)


@router.callback_query(F.data.startswith("admin:u:"))
async def cb_profile(callback: CallbackQuery, _: Callable[..., str]) -> None:
    if not await _guard(callback, _):
        return
    raw = (callback.data or "").rsplit(":", 1)[-1]
    if raw.lstrip("-").isdigit() and callback.message is not None:
        await _show_profile(callback.message, int(raw), _, edit=True)


@router.callback_query(F.data.startswith("admin:ub:") | F.data.startswith("admin:uu:"))
async def cb_ban_toggle(callback: CallbackQuery, _: Callable[..., str]) -> None:
    if not await _guard(callback, _):
        return
    _p, action, raw = (callback.data or "").split(":")
    uid = int(raw)
    if is_admin(uid):
        await safe_send(callback.message, _("an_cannot_ban_self"))
        return
    async with AsyncSessionLocal() as session:
        await crud.set_banned(session, uid, action == "ub")
    # The ban check caches users for 30 s; drop the cached row right away.
    try:
        from middlewares.user_check import _user_cache

        _user_cache.pop(uid, None)
    except Exception:  # noqa: BLE001
        pass
    await _show_profile(callback.message, uid, _, edit=True)


# --------------------------------------------------------------------------- #
# 📁 Excel export
# --------------------------------------------------------------------------- #
def _build_xlsx(summary: list[tuple[str, Any]], data: dict[str, list[list[Any]]], titles: dict[str, str]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

    def plain(v: Any) -> Any:
        if isinstance(v, datetime):
            return v.replace(tzinfo=None)
        if isinstance(v, str):
            # yt-dlp error texts carry ANSI colour codes (\x1b[0;31m...) that
            # Excel rejects; strip every control character it cannot store.
            return ILLEGAL_CHARACTERS_RE.sub("", v)
        return v

    wb = Workbook()
    ws = wb.active
    ws.title = titles["summary"]
    for row in summary:
        ws.append(list(row))
    ws.column_dimensions["A"].width = 38
    ws.column_dimensions["B"].width = 18
    for cell in ws["A"]:
        cell.font = Font(bold=True)

    head_fill = PatternFill("solid", fgColor="DDEBF7")
    for key in ("users", "downloads"):
        sheet = wb.create_sheet(titles[key])
        rows = data[key]
        sheet.append([titles.get(f"col_{c}", c) for c in rows[0]])
        for r in rows[1:]:
            sheet.append([plain(v) for v in r])
        for cell in sheet[1]:
            cell.font = Font(bold=True)
            cell.fill = head_fill
            cell.alignment = Alignment(vertical="center")
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for i, col in enumerate(sheet.iter_cols(min_row=1, max_row=min(sheet.max_row, 300)), 1):
            width = max(len(str(c.value)) if c.value is not None else 0 for c in col)
            sheet.column_dimensions[get_column_letter(i)].width = min(max(10, width + 2), 60)
        for row in sheet.iter_rows(min_row=2):
            for c in row:
                if isinstance(c.value, datetime):
                    c.number_format = "dd.mm.yyyy hh:mm"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@router.callback_query(F.data == "admin:xlsx")
async def cb_export(callback: CallbackQuery, _: Callable[..., str]) -> None:
    if not await _guard(callback, _):
        return
    status = await safe_send(callback.message, _("an_export_wait"))
    try:
        async with AsyncSessionLocal() as session:
            a = await an.activity(session)
            usage = await an.feature_usage(session, days=3650)
            data = await an.export_rows(session)
        summary = [
            (_("an_x_generated"), datetime.now(an.TASHKENT).strftime("%d.%m.%Y %H:%M")),
            (_("an_x_total"), a.total),
            (_("an_x_active", d=1), a.active[1]),
            (_("an_x_active", d=7), a.active[7]),
            (_("an_x_active", d=30), a.active[30]),
            (_("an_x_new", d=7), a.new[7]),
            (_("an_x_new", d=30), a.new[30]),
            (_("an_x_blocked"), a.blocked),
            (_("an_x_banned"), a.banned),
            (_("an_x_downloads"), len(data["downloads"]) - 1),
            (_("an_x_shazam"), usage.shazam),
            (_("an_x_saved"), usage.saved_songs),
            ("", ""),
            *[(f"🌐 {code}", n) for code, n in a.languages],
            ("", ""),
            *[(f"📥 {_PLATFORMS.get(p, p)}", n) for p, n in usage.by_platform],
        ]
        titles = {
            "summary": _("an_x_sheet_summary"), "users": _("an_x_sheet_users"), "downloads": _("an_x_sheet_downloads"),
            **{f"col_{c}": _(f"an_x_col_{c}") for c in (
                "user_id", "full_name", "username", "language", "created_at", "last_seen", "downloads",
                "blocked", "banned", "user", "platform", "type", "status", "title", "url", "error",
            )},
        }
        content = await asyncio.to_thread(_build_xlsx, summary, data, titles)
        name = f"yukla_stats_{datetime.now(an.TASHKENT):%Y-%m-%d_%H-%M}.xlsx"
        await callback.message.answer_document(
            BufferedInputFile(content, filename=name),
            caption=_("an_export_done", users=a.total, downloads=len(data["downloads"]) - 1),
        )
    except Exception:  # noqa: BLE001
        logger.exception("Excel export failed")
        await safe_send(callback.message, _("error_generic"))
    finally:
        if status is not None:
            try:
                await status.delete()
            except Exception:  # noqa: BLE001
                pass


__all__ = ["router", "activity_text", "top_text", "profile_text", "LookupState"]
