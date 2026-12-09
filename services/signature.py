"""
services/signature.py — append a branding signature to media captions.
"""

from __future__ import annotations

from typing import Callable

from config import settings


def _utf16_len(text: str) -> int:
    """Length in UTF-16 code units — what Telegram counts against its limits."""
    return len(text.encode("utf-16-le")) // 2


def _truncate_utf16(text: str, limit: int) -> str:
    """Truncate `text` so it fits within `limit` UTF-16 code units."""
    out: list[str] = []
    used = 0
    for ch in text:
        width = 2 if ord(ch) > 0xFFFF else 1
        if used + width > limit:
            break
        out.append(ch)
        used += width
    return "".join(out)


# Media kind -> locale key of the "@bot orqali ..." line.
_KIND_KEYS = {
    "audio": "caption_audio",
    "voice": "caption_audio",
    "video": "caption_video",
    "photo": "caption_photo",
    "document": "caption_document",
}


def bot_name() -> str:
    """The bot's @username without '@' (resolved at startup in bot.py)."""
    return (settings.bot_username or "").lstrip("@")


def brand_line(_: Callable[..., str], kind: str = "audio") -> str:
    """'🎵 @bot orqali ...' line for a media kind ('' if the name is unknown)."""
    name = bot_name()
    if not name:
        return ""
    return _(_KIND_KEYS.get(kind, "caption_document"), bot=name)


def branded(caption: str | None, _: Callable[..., str], kind: str = "audio") -> str:
    """
    Caption + the bot's @username line, within Telegram's 1024-character
    (UTF-16 code unit) limit. Every media the bot sends goes through this,
    so the bot's name travels with every forwarded file.

        "✨ 8D effekti qo'shildi!\n\n🎵 @Bot orqali istagan musiqangizni ..."
    """
    signature = brand_line(_, kind)
    caption = (caption or "").strip()
    max_total = 1024
    if not signature:
        return _truncate_utf16(caption, max_total)
    if not caption:
        return _truncate_utf16(signature, max_total)
    separator = "\n\n"
    room = max_total - _utf16_len(signature) - _utf16_len(separator)
    if room < 0:
        return _truncate_utf16(signature, max_total)
    if _utf16_len(caption) > room:
        caption = _truncate_utf16(caption, max(0, room - 3)).rstrip() + "..."
    return f"{caption}{separator}{signature}"


def with_signature(caption: str, _: Callable[..., str], kind: str = "audio") -> str:
    """Backward-compatible alias of `branded`."""
    return branded(caption, _, kind)


__all__ = ["bot_name", "brand_line", "branded", "with_signature"]
