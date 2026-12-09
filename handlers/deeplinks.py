"""
handlers/deeplinks.py — /start payloads (t.me/<bot>?start=<payload>).

    yt_<video_id>  download that YouTube video as audio (inline-mode button)
    pl_<code>      open a shared playlist (see handlers/menu_commands.py)

`handle_deep_link` returns True when the payload was recognised.
"""

from __future__ import annotations

import logging
import re
from typing import Callable

from aiogram.types import Message

logger = logging.getLogger(__name__)

_YT_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")


async def handle_deep_link(message: Message, _: Callable[..., str], payload: str) -> bool:
    """Run the action encoded in a /start payload. True if handled."""
    kind, _sep, value = payload.partition("_")

    if kind == "yt" and _YT_ID.match(value):
        # Local import: handlers.download is heavy and imports many services.
        from handlers.download import _schedule_download
        from utils.telegram import send_processing_message

        status = await send_processing_message(message)
        _schedule_download(
            message, _, f"https://www.youtube.com/watch?v={value}", "youtube",
            as_audio=True, status=status,
        )
        return True

    if kind == "pl" and value:
        from handlers.menu_commands import open_shared_playlist

        await open_shared_playlist(message, _, value)
        return True

    logger.info("Unknown /start payload: %r", payload[:64])
    return False


__all__ = ["handle_deep_link"]
