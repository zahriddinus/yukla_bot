"""
handlers/settings.py — user settings: language, history, help.

Accessible through the /settings command, the reply-keyboard buttons
and inline callbacks (settings:lang / settings:history / ...).
"""

from __future__ import annotations

import logging
from typing import Callable

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from database import AsyncSessionLocal
from database import crud
from keyboards.language import language_row
from keyboards.main_menu import settings_keyboard
from middlewares.i18n import translator
from utils.telegram import safe_edit, user_id_of, user_id_of_callback

logger = logging.getLogger(__name__)

router: Router = Router(name="settings")


def _localized_labels(key: str) -> set[str]:
    """Return the label of a locale key in every supported language."""
    return {
        translator.t(code, key) for code in ("uz", "ru", "en")
    }


# --------------------------------------------------------------------------- #
# Entry points: /settings command and reply-keyboard buttons
# --------------------------------------------------------------------------- #
@router.message(Command("settings"))
async def cmd_settings(
    message: Message,
    _: Callable[..., str],
    lang: str,
) -> None:
    """Show the settings menu."""
    await message.answer(
        _("settings"),
        reply_markup=settings_keyboard(lang, _),
    )


@router.message(Command("history"))
async def cmd_history(message: Message, _: Callable[..., str]) -> None:
    """Show the download / recognition history (command form)."""
    await message.answer(await _history_text(user_id_of(message), _))


@router.message(F.text.in_(_localized_labels("settings")))
async def settings_button(message: Message, _: Callable[..., str], lang: str) -> None:
    """Same as /settings, triggered from the reply keyboard."""
    await message.answer(_("settings"), reply_markup=settings_keyboard(lang, _))


@router.message(F.text.in_(_localized_labels("history")))
async def history_button(message: Message, _: Callable[..., str]) -> None:
    """Show the user's download / recognition history."""
    await message.answer(await _history_text(user_id_of(message), _))


@router.message(F.text.in_(_localized_labels("help")))
async def help_button(message: Message, _: Callable[..., str]) -> None:
    """Show the help text."""
    from config import settings as app_settings

    await message.answer(_("help_text", limit=app_settings.max_file_size_mb, bot=(app_settings.bot_username or "").lstrip("@")))


# --------------------------------------------------------------------------- #
# Inline callbacks
# --------------------------------------------------------------------------- #
@router.callback_query(F.data == "settings:lang")
async def settings_change_language(
    callback: CallbackQuery,
    _: Callable[..., str],
    lang: str,
) -> None:
    """Open the language selection menu from settings."""
    # Answer IMMEDIATELY (FIX 1): the callback must never expire while the
    # edit below runs. This is the ONLY callback.answer() in this handler.
    await callback.answer()
    await safe_edit(
        callback.message,
        _("choose_language"),
        reply_markup=language_row(lang),
    )


@router.callback_query(F.data == "settings:history")
async def settings_history(callback: CallbackQuery, _: Callable[..., str], lang: str) -> None:
    """Show history inline (edits the current message)."""
    # Answer IMMEDIATELY (FIX 1) — before the DB query in _history_text().
    await callback.answer()
    text = await _history_text(user_id_of_callback(callback), _)
    # Guarded edit (FIX 3) — ignores "message is not modified".
    await safe_edit(callback.message, text, reply_markup=settings_keyboard(lang, _))


@router.callback_query(F.data == "settings:help")
async def settings_help(callback: CallbackQuery, _: Callable[..., str], lang: str) -> None:
    """Show help inline."""
    from config import settings as app_settings

    # Answer IMMEDIATELY (FIX 1).
    await callback.answer()
    # Guarded edit (FIX 3).
    await safe_edit(
        callback.message,
        _("help_text", limit=app_settings.max_file_size_mb, bot=(app_settings.bot_username or "").lstrip("@")),
        reply_markup=settings_keyboard(lang, _),
    )


@router.callback_query(F.data == "settings:back")
async def settings_back(callback: CallbackQuery, _: Callable[..., str], lang: str) -> None:
    """Return to the settings menu."""
    # Answer IMMEDIATELY (FIX 1).
    await callback.answer()
    await safe_edit(
        callback.message,
        _("settings"),
        reply_markup=settings_keyboard(lang, _),
    )


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
async def _history_text(user_id: int, _: Callable[..., str]) -> str:
    """
    Build the localized history text: recent downloads + recognitions.
    """
    try:
        async with AsyncSessionLocal() as session:
            downloads = await crud.recent_downloads(session, user_id, limit=8)
            history = await crud.recent_history(session, user_id, limit=8)
    except Exception:  # noqa: BLE001
        logger.exception("Failed to load history for %s", user_id)
        return _("error_generic")

    if not downloads and not history:
        return _("history_empty")

    lines: list[str] = [_("history_title"), ""]
    if downloads:
        lines.append("⬇️")
        for row in downloads:
            url = (row.url or "")[:60]
            mark = "✅" if row.status == "done" else "❌"
            lines.append(f"{mark} {row.platform}: {url}")
    if history:
        lines.append("")
        lines.append("🎧")
        for item in history:
            lines.append(f"🎵 {item.artist or '?'} — {item.title or '?'}")
    return "\n".join(lines)


__all__ = ["router"]
