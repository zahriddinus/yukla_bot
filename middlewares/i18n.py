"""
middlewares/i18n.py — internationalisation middleware.

Loads translations from `locales/<lang>.json` and injects a translation
function `_` into every handler:

    async def some_handler(message: Message, _: Callable[..., str]) -> None:
        await message.answer(_("welcome", bot_username="MyBot"))

The user's language is read from `users.language` in the database
(default: uz) and cached in memory for speed.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from aiogram import BaseMiddleware
from aiogram.types import TelegramObject

from config import settings
from database import AsyncSessionLocal
from database import crud

logger = logging.getLogger(__name__)

LOCALES_DIR = Path(__file__).resolve().parent.parent / "locales"


class Translator:
    """
    Loads and caches locale JSON files.

    Usage:
        translator.load()
        text = translator.t("uz", "welcome", bot_username="MyBot")
    """

    def __init__(self) -> None:
        """Start with an empty cache; call load() once at startup."""
        self._data: dict[str, dict[str, str]] = {}

    def load(self) -> None:
        """Read every .json file from the locales directory into memory."""
        for code in settings.supported_languages:
            path = LOCALES_DIR / f"{code}.json"
            try:
                with path.open("r", encoding="utf-8") as handle:
                    self._data[code] = json.load(handle)
                logger.info("Loaded locale %s (%d keys)", code, len(self._data[code]))
            except FileNotFoundError:
                logger.error("Locale file not found: %s", path)
                self._data[code] = {}
            except json.JSONDecodeError as exc:
                logger.error("Invalid JSON in %s: %s", path, exc)
                self._data[code] = {}

    def t(self, language: Optional[str], key: str, **kwargs: Any) -> str:
        """
        Translate `key` into `language`, formatting {placeholders}.

        Falls back to the default language, then to the key itself,
        so a missing translation never crashes the bot.
        """
        lang = language if language in self._data else settings.default_language
        template = self._data.get(lang, {}).get(key)
        if template is None:
            template = self._data.get(settings.default_language, {}).get(key)
        if template is None:
            logger.warning("Missing translation key: %s (%s)", key, language)
            return key
        if kwargs:
            try:
                return template.format(**kwargs)
            except (KeyError, IndexError) as exc:
                logger.warning("Format error for key %s: %s", key, exc)
                return template
        return template


# Global translator instance used across the whole project
translator = Translator()

# Load the locale files immediately: some inline-keyboard filters are built
# at handler import time and therefore need the translations to be ready.
translator.load()

# Simple in-memory cache: user_id -> language code
_language_cache: dict[int, str] = {}


def invalidate_language_cache(user_id: int) -> None:
    """Drop the cached language of a user (called after /settings change)."""
    _language_cache.pop(user_id, None)


async def resolve_language(user_id: Optional[int]) -> str:
    """
    Return the user's language code, reading it from the DB once
    and caching the result in memory.
    """
    if user_id is None:
        return settings.default_language
    cached = _language_cache.get(user_id)
    if cached:
        return cached
    try:
        async with AsyncSessionLocal() as session:
            user = await crud.get_user(session, user_id)
        language = user.language if user else settings.default_language
    except Exception:  # noqa: BLE001 - never break the handler because of i18n
        logger.exception("Failed to resolve language for %s", user_id)
        language = settings.default_language
    if language not in settings.supported_languages:
        language = settings.default_language
    _language_cache[user_id] = language
    return language


class I18nMiddleware(BaseMiddleware):
    """
    Resolves the user's language and passes a translator function
    into the handler via `data["_"]`.
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        """Main middleware entry point — inject `_` and `lang` into handler data."""
        user = getattr(event, "from_user", None)
        user_id: Optional[int] = user.id if user else None
        language = await resolve_language(user_id)

        def _(key: str, **kwargs: Any) -> str:
            """Translate a key with optional {placeholders}."""
            return translator.t(language, key, **kwargs)

        data["_"] = _
        data["lang"] = language
        return await handler(event, data)
