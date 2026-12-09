"""
handlers/start.py — /start command and language selection.

Flow:
    /start  ->  language menu (inline buttons)  ->  welcome message
Later calls of /start go straight to the welcome message.
"""

from __future__ import annotations

import logging
from typing import Callable

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, Message

from config import settings
from database import AsyncSessionLocal
from database import crud
from keyboards.language import LANGUAGE_NAMES, language_keyboard
from keyboards.main_menu import add_to_group_keyboard
from middlewares.i18n import invalidate_language_cache, translator
from utils.telegram import user_id_of, user_id_of_callback

logger = logging.getLogger(__name__)

# Router instance — registered in bot.py
router: Router = Router(name="start")


@router.message(CommandStart())
async def cmd_start(
    message: Message,
    _: Callable[..., str],
    lang: str,
    command: CommandObject,
) -> None:
    """
    Handle /start.

    First visit: ask for the language with inline buttons.
    Returning visit: show the localized welcome text + main menu.
    """
    if message.from_user is None:
        return

    try:
        async with AsyncSessionLocal() as session:
            user, _is_new = await crud.get_or_create_user(
                session,
                user_id=user_id_of(message),
                username=message.from_user.username,
                full_name=message.from_user.full_name,
                is_bot=bool(message.from_user.is_bot),
            )
            onboarded = bool(user.onboarded)
    except Exception:  # noqa: BLE001 - DB problems must not crash /start
        logger.exception("Failed to load user %s", user_id_of(message))
        onboarded = True  # do not block the user on DB errors

    # Deep link (t.me/<bot>?start=<payload>): run its action first, so a
    # brand-new user still gets the song they clicked for.
    payload = (command.args or "").strip()
    if payload:
        from handlers.deeplinks import handle_deep_link

        if await handle_deep_link(message, _, payload) and onboarded:
            return

    bot_username = (await message.bot.get_me()).username

    if not onboarded:
        # New user: show the language selection menu
        await message.answer(
            _("choose_language"),
            reply_markup=language_keyboard(),
        )
        return

    # Returning user: welcome text in their language.
    # The "➕ Guruhga qo'shish" inline button is attached to this message so
    # the user can add the bot to a group right from the welcome screen.
    await message.answer(
        translator.t(lang, "welcome", bot_username=bot_username),
        reply_markup=add_to_group_keyboard(),
    )


@router.callback_query(F.data.startswith("lang:"))
async def on_language_selected(
    callback: CallbackQuery,
    _: Callable[..., str],
) -> None:
    """
    Handle language button presses: "lang:uz" / "lang:ru" / "lang:en".

    Saves the choice in the DB, refreshes the i18n cache and shows
    the welcome message in the selected language.
    """
    # Answer IMMEDIATELY so the callback never expires while the DB write
    # and get_me() call run below. A callback can only be answered once,
    # so this is the ONLY callback.answer() call in this handler.
    await callback.answer()

    if callback.data is None or callback.from_user is None:
        return

    code = callback.data.split(":", 1)[1]
    if code not in settings.supported_languages:
        await callback.message.answer(_("error_generic"))
        return

    try:
        async with AsyncSessionLocal() as session:
            await crud.set_language(session, user_id_of_callback(callback), code)
    except Exception:  # noqa: BLE001
        logger.exception("Failed to save language for %s", user_id_of_callback(callback))

    # Drop the stale cached language so the next message uses the new one
    invalidate_language_cache(user_id_of_callback(callback))

    bot_username = (await callback.bot.get_me()).username
    welcome = translator.t(code, "welcome", bot_username=bot_username)

    try:
        # Replace the language menu with the welcome message.
        # No reply keyboard is attached anymore — only the Telegram
        # command "Menu" button (configured in bot.py) remains.
        await callback.message.edit_text(welcome)
    except Exception:  # noqa: BLE001 - message not modified / too old
        await callback.message.answer(welcome)


@router.message(Command("help"))
async def cmd_help(message: Message, _: Callable[..., str]) -> None:
    """Handle /help — show the localized help text."""
    await message.answer(
        _("help_text", limit=settings.max_file_size_mb, bot=(settings.bot_username or "").lstrip("@")),
    )


__all__ = ["router", "LANGUAGE_NAMES"]
