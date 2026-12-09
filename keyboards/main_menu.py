"""
keyboards/main_menu.py — reply and inline keyboards for the main menus.

Every visible label comes from the locale files through a translator
function `_` passed by the caller (never hardcoded text).
"""

from __future__ import annotations

from typing import Callable, Optional

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder

from config import settings
from keyboards.language import language_row

# Translator signature: _(key, **placeholders) -> str
Translator = Callable[..., str]


def _noop(key: str, **kwargs: object) -> str:
    """Fallback translator used when no locale function is provided."""
    return key


def main_keyboard(_: Optional[Translator] = None) -> ReplyKeyboardMarkup:
    """
    Main reply keyboard shown after the language is selected.

    Buttons: Settings / Help (localized).
    """
    _ = _ or _noop
    builder = ReplyKeyboardBuilder()
    builder.button(text=_("settings"))
    builder.button(text=_("help"))
    builder.adjust(2)
    return builder.as_markup(resize_keyboard=True, input_field_placeholder="🔗 ...")


def add_to_group_keyboard() -> InlineKeyboardMarkup:
    """
    Inline keyboard with a single URL button that opens Telegram's
    'Add to group' dialog for this bot.

    Uses settings.bot_username; an empty t.me/<empty> link is not allowed,
    so if the username is missing we return an empty markup.
    """
    username = (settings.bot_username or "").lstrip("@")
    if not username:
        return InlineKeyboardMarkup(inline_keyboard=[])
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="➕ Guruhga qo'shish",
                    url=f"https://t.me/{username}?startgroup=true",
                )
            ]
        ]
    )


def settings_keyboard(language: str, _: Optional[Translator] = None) -> InlineKeyboardMarkup:
    """
    Inline keyboard inside /settings: change language, help.

    Args:
        language: current user language (marked with ✅ in the row).
        _: translator function.
    """
    _ = _ or _noop
    builder = InlineKeyboardBuilder()
    builder.button(text=_("change_language"), callback_data="settings:lang")
    builder.button(text=_("help"), callback_data="settings:help")
    for button in _flatten(language_row(language)):
        builder.button(text=button.text, callback_data=button.callback_data)
    builder.adjust(2, 3)
    return builder.as_markup()


def _flatten(markup: InlineKeyboardMarkup) -> list[InlineKeyboardButton]:
    """Flatten an inline keyboard markup into a plain list of buttons."""
    return [btn for row in markup.inline_keyboard for btn in row]


def history_keyboard(
    entries: list[tuple[str, str]], _: Optional[Translator] = None
) -> InlineKeyboardMarkup:
    """
    Inline keyboard listing history items.

    Args:
        entries: list of (label, callback_data) pairs.
        _: translator function (for the Back button).
    """
    _ = _ or _noop
    builder = InlineKeyboardBuilder()
    for label, data in entries:
        builder.button(text=label[:64], callback_data=data)
    builder.button(text=_("back"), callback_data="settings:back")
    builder.adjust(1)
    return builder.as_markup()


def admin_keyboard(_: Optional[Translator] = None) -> InlineKeyboardMarkup:
    """Admin panel: stats, activity, tops, user lookup, Excel export, server, users, broadcast, cache, ban."""
    _ = _ or _noop
    builder = InlineKeyboardBuilder()
    builder.button(text=_("admin_stats_btn"), callback_data="admin:stats")
    builder.button(text=_("admin_activity_btn"), callback_data="admin:act")
    builder.button(text=_("admin_top_btn"), callback_data="admin:top")
    builder.button(text=_("admin_find_btn"), callback_data="admin:find")
    builder.button(text=_("admin_export_btn"), callback_data="admin:xlsx")
    builder.button(text=_("admin_server_btn"), callback_data="admin:server")
    builder.button(text=_("admin_users"), callback_data="admin:users:1")
    builder.button(text=_("admin_broadcast"), callback_data="admin:broadcast")
    builder.button(text=_("admin_cache_btn"), callback_data="admin:cache")
    builder.button(text=_("admin_refresh"), callback_data="admin:stats")
    builder.button(text=_("admin_ban"), callback_data="admin:ban")
    builder.button(text=_("admin_unban"), callback_data="admin:unban")
    builder.adjust(2)
    return builder.as_markup()


def broadcast_confirm_keyboard(_: Optional[Translator] = None) -> InlineKeyboardMarkup:
    """Confirmation inline keyboard for smart broadcast (Send / Cancel)."""
    _ = _ or _noop
    builder = InlineKeyboardBuilder()
    builder.button(text=_("confirm_send"), callback_data="admin:broadcast:confirm")
    builder.button(text=_("cancel"), callback_data="admin:broadcast:cancel")
    builder.adjust(2)
    return builder.as_markup()


def admin_server_keyboard(_: Optional[Translator] = None) -> InlineKeyboardMarkup:
    """Inline keyboard for system stats panel (Refresh / Back)."""
    _ = _ or _noop
    builder = InlineKeyboardBuilder()
    builder.button(text=_("admin_refresh"), callback_data="admin:server")
    builder.button(text=_("back"), callback_data="admin:menu")
    builder.adjust(2)
    return builder.as_markup()


def admin_clear_cache_confirm_keyboard(_: Optional[Translator] = None) -> InlineKeyboardMarkup:
    """Confirmation inline keyboard for clearing media cache."""
    _ = _ or _noop
    builder = InlineKeyboardBuilder()
    builder.button(text=_("admin_cache_confirm"), callback_data="admin:cache:confirm")
    builder.button(text=_("admin_cache_cancel"), callback_data="admin:menu")
    builder.adjust(2)
    return builder.as_markup()


def admin_users_pagination_keyboard(
    page: int,
    total_pages: int,
    _: Optional[Translator] = None,
) -> InlineKeyboardMarkup:
    """
    Inline keyboard for the paginated admin user list.

    Row 1: [⬅️ Oldingi] [page/total] [Keyingi ➡️]
    Row 2: [🔄 Refresh] [⬅️ Back]
    """
    _ = _ or _noop
    builder = InlineKeyboardBuilder()

    if total_pages > 1:
        prev_cb = f"admin:users:{page - 1}" if page > 1 else "admin:users:first"
        next_cb = f"admin:users:{page + 1}" if page < total_pages else "admin:users:last"
        builder.button(text=_("prev_page"), callback_data=prev_cb)
        builder.button(text=f"{page}/{total_pages}", callback_data=f"admin:users:{page}")
        builder.button(text=_("next_page"), callback_data=next_cb)
        builder.adjust(3)

    builder.row(
        InlineKeyboardButton(text=_("admin_refresh"), callback_data=f"admin:users:{page}"),
        InlineKeyboardButton(text=_("back"), callback_data="admin:menu"),
    )
    return builder.as_markup()


def cancel_keyboard(_: Optional[Translator] = None) -> InlineKeyboardMarkup:
    """Small inline keyboard with a single Cancel button."""
    _ = _ or _noop
    builder = InlineKeyboardBuilder()
    builder.button(text=_("cancel"), callback_data="admin:cancel")
    return builder.as_markup()


def back_keyboard(_: Optional[Translator] = None) -> InlineKeyboardMarkup:
    """Back button that returns to the settings menu."""
    _ = _ or _noop
    builder = InlineKeyboardBuilder()
    builder.button(text=_("back"), callback_data="settings:back")
    return builder.as_markup()


def remove_keyboard() -> ReplyKeyboardRemove:
    """Remove the reply keyboard (used when switching context)."""
    return ReplyKeyboardRemove()
