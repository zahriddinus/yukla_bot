"""
keyboards/language.py — inline keyboard for language selection.

Used both in /start (first launch) and in /settings (change language).
"""

from __future__ import annotations

from aiogram.types import InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

# Display names of the supported languages
LANGUAGE_NAMES: dict[str, str] = {
    "uz": "🇺🇿 O‘zbekcha",
    "ru": "🇷🇺 Русский",
    "en": "🇬🇧 English",
}


def language_keyboard() -> InlineKeyboardMarkup:
    """
    Build the full language selection keyboard (one button per language).

    Callback data format: "lang:<code>"  (handled in handlers.start).
    """
    builder = InlineKeyboardBuilder()
    for code, name in LANGUAGE_NAMES.items():
        builder.button(text=name, callback_data=f"lang:{code}")
    builder.adjust(1)  # one button per row
    return builder.as_markup()


def language_row(current: str) -> InlineKeyboardMarkup:
    """
    Build a compact horizontal row with all languages (used in /settings).

    The currently active language gets a ✅ marker.

    Args:
        current: currently selected language code.
    """
    builder = InlineKeyboardBuilder()
    for code, name in LANGUAGE_NAMES.items():
        label = f"✅ {name}" if code == current else name
        builder.button(text=label, callback_data=f"lang:{code}")
    builder.adjust(3)  # three buttons in one row
    return builder.as_markup()
