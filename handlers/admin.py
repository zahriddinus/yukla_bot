"""
handlers/admin.py — admin panel for the bot owner.

Features:
  * statistics (users, downloads, recognitions, bans)
  * user list
  * broadcast to all users (with FSM state)
  * ban / unban users (with FSM state)

Only the account configured in ADMIN_ID (.env) can use it.
"""

from __future__ import annotations

import asyncio
import html
import logging
from typing import Callable

from aiogram import F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from config import settings
from database import AsyncSessionLocal
from database import crud
from keyboards.main_menu import (
    admin_clear_cache_confirm_keyboard,
    admin_keyboard,
    admin_server_keyboard,
    admin_users_pagination_keyboard,
    broadcast_confirm_keyboard,
    cancel_keyboard,
)
from utils.telegram import safe_edit, user_id_of, user_id_of_callback

logger = logging.getLogger(__name__)

router: Router = Router(name="admin")


class AdminState(StatesGroup):
    """FSM states used by the broadcast / ban flows."""

    broadcasting: State = State()
    confirm_broadcast: State = State()
    banning: State = State()
    unbanning: State = State()


def is_admin(user_id: int | None) -> bool:
    """True only for the configured bot owner."""
    return user_id == settings.admin_id


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
@router.message(Command("admin"))
async def cmd_admin(message: Message, _: Callable[..., str]) -> None:
    """Open the admin panel (owner only)."""
    uid = user_id_of(message)
    if uid == 0:
        return
    if not is_admin(uid):
        await message.answer(_("admin_only"))
        return
    await message.answer(_("admin_panel"), reply_markup=admin_keyboard(_))


@router.message(Command("stats"))
async def cmd_stats(message: Message, _: Callable[..., str]) -> None:
    """Shortcut: show statistics directly (owner only)."""
    uid = user_id_of(message)
    if uid == 0:
        return
    if not is_admin(uid):
        await message.answer(_("admin_only"))
        return
    await message.answer(await _stats_text(_))


@router.message(Command("report"))
async def cmd_report(message: Message, _: Callable[..., str]) -> None:
    """Send the daily report now: /report = yesterday, /report today = today so far."""
    uid = user_id_of(message)
    if uid == 0:
        return
    if not is_admin(uid):
        await message.answer(_("admin_only"))
        return
    from datetime import datetime, timedelta

    from services.daily_report import TASHKENT, send_report  # local: flat import graph

    arg = (message.text or "").split(maxsplit=1)[1:]
    now = datetime.now(TASHKENT)
    day = now if arg and arg[0].lower() in ("today", "bugun", "сегодня") else now - timedelta(days=1)
    try:
        await send_report(message.bot, chat_id=uid, day=day)
    except Exception:  # noqa: BLE001 - report instead of crashing the handler
        logger.exception("Manual report failed")
        await message.answer(_("error_generic"))


@router.message(Command("backup"))
async def cmd_backup(message: Message, _: Callable[..., str]) -> None:
    """Send a fresh database backup right now (owner only)."""
    uid = user_id_of(message)
    if uid == 0:
        return
    if not is_admin(uid):
        await message.answer(_("admin_only"))
        return
    from services.backup import send_backup  # local: keeps import graph flat

    status = await message.answer(_("backup_in_progress"))
    try:
        result = await send_backup(message.bot, chat_id=uid)
    except Exception:  # noqa: BLE001 - report instead of crashing the handler
        logger.exception("Manual backup failed")
        await status.edit_text(_("backup_failed"))
        return
    if result is None:
        await status.edit_text(_("backup_unavailable"))
        return
    try:
        await status.delete()
    except Exception:  # noqa: BLE001 - cosmetic
        pass


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext, _: Callable[..., str]) -> None:
    """Cancel the current admin action (broadcast / ban)."""
    uid = user_id_of(message)
    if uid == 0 or not is_admin(uid):
        # Let a lower-priority router (e.g. the /round flow) handle /cancel.
        raise SkipHandler()
    await state.clear()
    await message.answer(_("cancel"))


# --------------------------------------------------------------------------- #
# Panel callbacks
# --------------------------------------------------------------------------- #
@router.callback_query(F.data == "admin:stats")
async def cb_stats(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """Show statistics in the panel message."""
    if not is_admin(user_id_of_callback(callback)):
        await callback.answer(_("admin_only"), show_alert=True)
        return
    # Answer IMMEDIATELY (FIX 1) — before the DB query inside _stats_text().
    await callback.answer()
    # Guarded edit (FIX 3).
    await safe_edit(
        callback.message, await _stats_text(_), reply_markup=admin_keyboard(_)
    )


@router.callback_query(F.data == "admin:menu")
async def cb_menu(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """Return to the admin panel main menu."""
    if not is_admin(user_id_of_callback(callback)):
        await callback.answer(_("admin_only"), show_alert=True)
        return
    await callback.answer()
    await safe_edit(
        callback.message, _("admin_panel"), reply_markup=admin_keyboard(_)
    )


@router.callback_query(F.data == "admin:users:first")
async def cb_users_first(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """Alert when already on the first page of users."""
    if not is_admin(user_id_of_callback(callback)):
        await callback.answer(_("admin_only"), show_alert=True)
        return
    await callback.answer(_("already_first_page"), show_alert=True)


@router.callback_query(F.data == "admin:users:last")
async def cb_users_last(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """Alert when already on the last page of users."""
    if not is_admin(user_id_of_callback(callback)):
        await callback.answer(_("admin_only"), show_alert=True)
        return
    await callback.answer(_("already_last_page"), show_alert=True)


@router.callback_query(F.data == "admin:users")
@router.callback_query(F.data.startswith("admin:users:"))
async def cb_users(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """Show paginated registered users list."""
    if not is_admin(user_id_of_callback(callback)):
        await callback.answer(_("admin_only"), show_alert=True)
        return

    # Extract page number
    page = 1
    raw_data = callback.data or ""
    if raw_data.startswith("admin:users:"):
        parts = raw_data.split(":")
        if len(parts) >= 3 and parts[2].isdigit():
            page = max(1, int(parts[2]))

    # Answer IMMEDIATELY (FIX 1) — before the DB query below.
    await callback.answer()
    try:
        per_page = 30
        async with AsyncSessionLocal() as session:
            total_users = await crud.count_users(session)
            total_pages = max(1, (total_users + per_page - 1) // per_page)
            if page > total_pages:
                page = total_pages
            users = await crud.get_users_paginated(
                session, page=page, per_page=per_page
            )

        header = _(
            "admin_users_page",
            total=total_users,
            page=page,
            total_pages=total_pages,
        )
        lines = [header, ""]
        if not users:
            lines.append(_("admin_users_empty"))
        else:
            start = (page - 1) * per_page
            for index, user in enumerate(users, start=start + 1):
                flag = "🚫" if user.is_banned else "👤"
                # BUG 4: never build "@None" — fall back to the numeric id
                # and HTML-escape every user-controlled field.
                display_name = (
                    (user.full_name or "").strip() or f"ID:{user.user_id}"
                )
                handle = (
                    f"@{user.username}" if user.username else "(no username)"
                )
                language = user.language or settings.default_language
                lines.append(
                    f"{flag} {index}. {html.escape(display_name)} — "
                    f"{html.escape(handle)} — "
                    f"<code>{user.user_id}</code> — "
                    f"{html.escape(language)}"
                )

        markup = admin_users_pagination_keyboard(page, total_pages, _)
        # Guarded edit (FIX 3).
        await safe_edit(
            callback.message,
            "\n".join(lines)[:4000],
            reply_markup=markup,
            parse_mode="HTML",
        )
    except Exception:  # noqa: BLE001
        logger.exception("admin users failed")


@router.callback_query(F.data == "admin:server")
async def cb_server(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """Show server system statistics (CPU, RAM, Disk, Uptime)."""
    if not is_admin(user_id_of_callback(callback)):
        await callback.answer(_("admin_only"), show_alert=True)
        return
    await callback.answer()
    text = _format_server_stats(_)
    await safe_edit(
        callback.message,
        text,
        reply_markup=admin_server_keyboard(_),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "admin:cache")
async def cb_cache_ask(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """Ask for confirmation before clearing media cache."""
    if not is_admin(user_id_of_callback(callback)):
        await callback.answer(_("admin_only"), show_alert=True)
        return
    await callback.answer()
    await safe_edit(
        callback.message,
        _("admin_cache_ask"),
        reply_markup=admin_clear_cache_confirm_keyboard(_),
    )


@router.callback_query(F.data == "admin:cache:confirm")
async def cb_cache_confirm(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """Clear all records from media_cache and report to admin."""
    if not is_admin(user_id_of_callback(callback)):
        await callback.answer(_("admin_only"), show_alert=True)
        return
    await callback.answer()
    try:
        async with AsyncSessionLocal() as session:
            count = await crud.clear_media_cache(session)
        logger.info("Cleared %d entries from media_cache", count)
        await safe_edit(
            callback.message,
            _("admin_cache_done"),
            reply_markup=admin_keyboard(_),
        )
    except Exception:
        logger.exception("Failed to clear media cache")
        await callback.message.answer(_("error_generic"))


@router.callback_query(F.data == "admin:broadcast")
async def cb_broadcast(callback: CallbackQuery, state: FSMContext, _: Callable[..., str]) -> None:
    """Ask the admin to type/send the broadcast message."""
    if not is_admin(user_id_of_callback(callback)):
        await callback.answer(_("admin_only"), show_alert=True)
        return
    # Answer IMMEDIATELY (FIX 1).
    await callback.answer()
    await state.set_state(AdminState.broadcasting)
    await callback.message.answer(
        _("admin_broadcast_ask"), reply_markup=cancel_keyboard(_)
    )


@router.callback_query(AdminState.confirm_broadcast, F.data == "admin:broadcast:cancel")
@router.callback_query(F.data == "admin:broadcast:cancel")
async def cb_broadcast_cancel(
    callback: CallbackQuery, state: FSMContext, _: Callable[..., str]
) -> None:
    """Cancel the pending broadcast."""
    if not is_admin(user_id_of_callback(callback)):
        await callback.answer(_("admin_only"), show_alert=True)
        return
    await callback.answer()
    await state.clear()
    await safe_edit(callback.message, _("admin_broadcast_stopped"), reply_markup=None)


@router.callback_query(AdminState.confirm_broadcast, F.data == "admin:broadcast:confirm")
async def cb_broadcast_confirm(
    callback: CallbackQuery, state: FSMContext, _: Callable[..., str]
) -> None:
    """Iterate through all users and copy the message to preserve media & formatting."""
    if not is_admin(user_id_of_callback(callback)):
        await callback.answer(_("admin_only"), show_alert=True)
        return
    await callback.answer()

    data = await state.get_data()
    await state.clear()

    chat_id = data.get("broadcast_chat_id")
    message_id = data.get("broadcast_message_id")
    if not chat_id or not message_id:
        await callback.message.answer(_("error_generic"))
        return

    progress_msg = await callback.message.answer("⌛ Broadcasting started...")

    sent = 0
    failed = 0

    try:
        async with AsyncSessionLocal() as session:
            users = await crud.list_users(session, limit=100_000)

        total = len(users)
        bot = callback.bot
        for i, user in enumerate(users):
            if user.is_banned or user.user_id == callback.from_user.id:
                continue

            try:
                await bot.copy_message(
                    chat_id=user.user_id,
                    from_chat_id=chat_id,
                    message_id=message_id,
                )
                sent += 1
            except Exception as exc:
                failed += 1
                from aiogram.exceptions import TelegramForbiddenError

                if isinstance(exc, TelegramForbiddenError):
                    async with AsyncSessionLocal() as session:
                        await crud.set_user_blocked(session, user.user_id)
                logger.debug("Broadcast failed for %s: %s", user.user_id, exc)

            # Update progress every 50 users
            if (i + 1) % 50 == 0:
                try:
                    await progress_msg.edit_text(
                        f"⌛ Broadcasting: {i+1}/{total}\n"
                        f"✅ Sent: {sent}\n"
                        f"❌ Failed: {failed}"
                    )
                except Exception:
                    pass

            await asyncio.sleep(0.05)
    except Exception:
        logger.exception("Broadcast crashed")
        await callback.message.answer(_("error_generic"))
        return

    try:
        await progress_msg.delete()
    except Exception:
        pass

    report = _("admin_broadcast_report", sent=sent, failed=failed)
    await callback.message.answer(report)


@router.callback_query(F.data == "admin:ban")
async def cb_ban(callback: CallbackQuery, state: FSMContext, _: Callable[..., str]) -> None:
    """Ask for the user id to ban."""
    if not is_admin(user_id_of_callback(callback)):
        await callback.answer(_("admin_only"), show_alert=True)
        return
    # Answer IMMEDIATELY (FIX 1).
    await callback.answer()
    await state.set_state(AdminState.banning)
    await callback.message.answer(
        _("admin_ban_ask"), reply_markup=cancel_keyboard(_)
    )


@router.callback_query(F.data == "admin:unban")
async def cb_unban(callback: CallbackQuery, state: FSMContext, _: Callable[..., str]) -> None:
    """Ask for the user id to unban."""
    if not is_admin(user_id_of_callback(callback)):
        await callback.answer(_("admin_only"), show_alert=True)
        return
    # Answer IMMEDIATELY (FIX 1).
    await callback.answer()
    await state.set_state(AdminState.unbanning)
    await callback.message.answer(
        _("admin_unban_ask"), reply_markup=cancel_keyboard(_)
    )


@router.callback_query(F.data == "admin:cancel")
async def cb_cancel(callback: CallbackQuery, state: FSMContext, _: Callable[..., str]) -> None:
    """Cancel button inside the admin flow."""
    if not is_admin(user_id_of_callback(callback)):
        await callback.answer(_("admin_only"), show_alert=True)
        return
    # Answer IMMEDIATELY (FIX 1).
    await callback.answer()
    await state.clear()
    await callback.message.answer(_("cancel"))


# --------------------------------------------------------------------------- #
# Stateful message handlers
# --------------------------------------------------------------------------- #
@router.message(AdminState.broadcasting)
async def process_broadcast_message(
    message: Message,
    state: FSMContext,
    _: Callable[..., str],
) -> None:
    """
    Save message_id and chat_id in state, then ask for confirmation with a preview.
    Accepts text, photo, video, document, audio, voice, or forwarded message.
    """
    uid = user_id_of(message)
    if uid == 0 or not is_admin(uid):
        await state.clear()
        return

    await state.update_data(
        broadcast_chat_id=message.chat.id,
        broadcast_message_id=message.message_id,
    )
    await state.set_state(AdminState.confirm_broadcast)

    await message.reply(
        _("admin_broadcast_confirm_ask"),
        reply_markup=broadcast_confirm_keyboard(_),
    )


@router.message(AdminState.banning)
async def process_ban(message: Message, state: FSMContext, _: Callable[..., str]) -> None:
    """Ban the user whose id was typed by the admin."""
    uid = user_id_of(message)
    if uid == 0 or not is_admin(uid):
        await state.clear()
        return
    await state.clear()

    user_id = _parse_id(message.text or "")
    if user_id is None:
        await message.answer(_("admin_id_invalid"))
        return

    try:
        async with AsyncSessionLocal() as session:
            user = await crud.get_user(session, user_id)
            if user is None:
                await message.answer(_("admin_user_not_found"))
                return
            await crud.set_banned(session, user_id, True)
    except Exception:  # noqa: BLE001
        logger.exception("Ban failed")
        await message.answer(_("error_generic"))
        return

    await message.answer(_("admin_banned", user_id=user_id))


@router.message(AdminState.unbanning)
async def process_unban(message: Message, state: FSMContext, _: Callable[..., str]) -> None:
    """Unban the user whose id was typed by the admin."""
    uid = user_id_of(message)
    if uid == 0 or not is_admin(uid):
        await state.clear()
        return
    await state.clear()

    user_id = _parse_id(message.text or "")
    if user_id is None:
        await message.answer(_("admin_id_invalid"))
        return

    try:
        async with AsyncSessionLocal() as session:
            user = await crud.get_user(session, user_id)
            if user is None:
                await message.answer(_("admin_user_not_found"))
                return
            await crud.set_banned(session, user_id, False)
    except Exception:  # noqa: BLE001
        logger.exception("Unban failed")
        await message.answer(_("error_generic"))
        return

    await message.answer(_("admin_unbanned", user_id=user_id))


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _parse_id(raw: str) -> int | None:
    """Parse a numeric Telegram id typed by the admin."""
    raw = raw.strip().split()[0] if raw.strip() else ""
    if raw.startswith("@"):
        return None  # usernames are not supported — ids only
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def _format_server_stats(_: Callable[..., str]) -> str:
    """Collect CPU, RAM, Disk, Uptime via psutil and format template."""
    import os
    import time
    import psutil

    cpu = psutil.cpu_percent(interval=None)
    ram = psutil.virtual_memory()
    disk_path = "C:\\" if os.name == "nt" else "/"
    try:
        disk = psutil.disk_usage(disk_path)
    except Exception:
        disk = psutil.disk_usage(os.path.abspath(os.sep))

    uptime_seconds = int(time.time() - psutil.boot_time())
    days, remainder = divmod(uptime_seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, _secs = divmod(remainder, 60)

    uptime_str = _("uptime_format", days=days, hours=hours, minutes=minutes)

    ram_used_mb = ram.used / (1024 * 1024)
    ram_total_gb = ram.total / (1024 * 1024 * 1024)
    disk_used_gb = disk.used / (1024 * 1024 * 1024)
    disk_total_gb = disk.total / (1024 * 1024 * 1024)

    return _(
        "admin_server_stats",
        cpu=f"{cpu:.1f}",
        ram_used=f"{ram_used_mb:.1f}",
        ram_total=f"{ram_total_gb:.1f}",
        ram_percent=ram.percent,
        disk_used=f"{disk_used_gb:.1f}",
        disk_total=f"{disk_total_gb:.1f}",
        disk_percent=disk.percent,
        uptime=uptime_str,
    )


_PLATFORM_ICONS: dict[str, tuple[str, str]] = {
    "youtube": ("🎬", "YouTube"),
    "instagram": ("📸", "Instagram"),
    "tiktok": ("🎵", "TikTok"),
    "snapchat": ("👻", "Snapchat"),
    "pinterest": ("📌", "Pinterest"),
    "likee": ("🌟", "Likee"),
    "threads": ("🧵", "Threads"),
}


async def _stats_text(_: Callable[..., str]) -> str:
    """Fetch statistics and format them with the locale template."""
    try:
        async with AsyncSessionLocal() as session:
            data = await crud.get_stats(session)
    except Exception:  # noqa: BLE001
        logger.exception("Stats query failed")
        return _("error_generic")

    text = _("admin_stats", **data)

    # Platform download breakdown (Feature 2: Detailed statistics)
    platforms: dict[str, int] = data.get("platforms") or {}
    if platforms:
        lines = ["", _("admin_stats_platforms")]
        for platform, count in sorted(
            platforms.items(), key=lambda item: item[1], reverse=True
        ):
            key = str(platform).lower()
            icon, name = _PLATFORM_ICONS.get(key, ("▫️", str(platform).capitalize()))
            formatted_count = _("count_items", count=count)
            lines.append(f"{icon} {name}: {formatted_count}")
        text = f"{text}\n" + "\n".join(lines)
    return text


__all__ = ["router", "AdminState", "is_admin"]
