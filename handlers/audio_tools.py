"""
handlers/audio_tools.py — the "🎛 Effektlar" menu under audio.

Callback data (token = services.audio_tools token, <= 17 chars):
    at:m:<T>       open the effects menu (sent as a reply to the audio)
    at:e:<fx>:<T>  apply an effect          (fx = key of AUDIO_FILTERS)

Legacy buttons from older messages ("fx_menu:<T>", "fx_8d:<T>", ...) are
still understood. Removed tools (lyrics, ringtone, voice message, minus)
answer with a short "this button no longer works" toast.

All ffmpeg work runs in background tasks behind the per-user gate, so a
long conversion never blocks other updates.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from aiogram import F, Router
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from services import audio_tools as at
from services.cleanup import FileLease
from services.signature import branded
from services.task_manager import spawn, user_download_gate
from utils.telegram import safe_delete, safe_edit, safe_send

logger = logging.getLogger(__name__)

router: Router = Router(name="audio_tools")

_SEND_TIMEOUT = 300
_BAD_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

# Effects offered under downloaded audio (in menu order).
MENU_EFFECTS: tuple[str, ...] = ("slow", "slowrev", "8d", "carr")


def _source_audio(callback: CallbackQuery) -> Any:
    """The audio message the menu belongs to (the button's own message or its reply target)."""
    msg = callback.message
    if msg is None:
        return None
    if msg.audio is not None:
        return msg.audio
    reply = getattr(msg, "reply_to_message", None)
    return reply.audio if reply is not None else None


def _file_name(audio: Any, suffix_label: str, ext: str) -> tuple[str, str]:
    """(title for Telegram, file name) for a produced file."""
    base = (getattr(audio, "title", None) or "Audio").strip() if audio else "Audio"
    title = f"{base} ({suffix_label})"[:64]
    safe = _BAD_NAME.sub("_", title)[:80] or "audio"
    return title, f"{safe}{ext}"


def tools_menu(token: str, _: Callable[..., str]) -> InlineKeyboardMarkup:
    """Effects grid, two per row."""
    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(MENU_EFFECTS), 2):
        rows.append([
            InlineKeyboardButton(text=_(at.EFFECT_LABELS[key]), callback_data=f"at:e:{key}:{token}")
            for key in MENU_EFFECTS[i : i + 2]
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _run_tool(
    callback: CallbackQuery,
    _: Callable[..., str],
    token: str,
    work: Callable[[Path], Awaitable[Optional[Path]]],
    send: Callable[[Message, Path], Awaitable[Any]],
) -> None:
    """
    Resolve the token, run `work(source)` and `send(chat_message, result)`
    in a background task with a progress message.
    """
    chat_msg = callback.message
    if chat_msg is None:
        return
    user_id = callback.from_user.id
    bot = callback.bot

    async def job() -> None:
        status = await safe_send(chat_msg, _("effect_processing"))
        result: Optional[Path] = None
        try:
            async with user_download_gate(user_id):
                source = await at.resolve_audio(token, bot)
                if source is None:
                    await _finish(status, chat_msg, _("fx_expired"))
                    return
                with FileLease([source]):
                    result = await work(source)
                if result is None:
                    await _finish(status, chat_msg, _("fx_failed"))
                    return
                with FileLease([result]):
                    await send(chat_msg, result)
                if status is not None:
                    await safe_delete(status)
        except Exception:  # noqa: BLE001 - never leave the user hanging
            logger.exception("Audio tool failed (token=%s)", token)
            await _finish(status, chat_msg, _("fx_failed"))
        finally:
            if result is not None:
                result.unlink(missing_ok=True)

    spawn(job())


async def _finish(status: Optional[Message], chat_msg: Message, text: str) -> None:
    """Show `text` in the status message (or a new one if it is gone)."""
    if status is None or not await safe_edit(status, text):
        await safe_send(chat_msg, text)


@router.callback_query(F.data.startswith("at:m:") | F.data.startswith("fx_menu:"))
async def open_menu(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """Show the effects menu as a reply to the audio (so effects know its title)."""
    await callback.answer()
    token = (callback.data or "").rsplit(":", 1)[-1]
    if callback.message is None or not token:
        return
    await callback.message.answer(
        _("tools_title"),
        reply_markup=tools_menu(token, _),
        reply_to_message_id=callback.message.message_id,
    )


@router.callback_query(
    F.data.startswith("at:e:")
    | F.data.startswith("fx_8d:")
    | F.data.startswith("fx_hall:")
    | F.data.startswith("fx_slowed:")
)
async def apply_effect(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """Apply an effect and send the result as audio."""
    data = callback.data or ""
    if data.startswith("at:e:"):
        pieces = data.split(":", 3)
        if len(pieces) != 4:
            await callback.answer()
            return
        effect, token = pieces[2], pieces[3]
    else:
        head, _sep, token = data.partition(":")
        effect = at.LEGACY_EFFECTS.get(head.removeprefix("fx_"), "")
    if effect not in MENU_EFFECTS:
        # e.g. Nightcore / Bass Boost buttons on old menus
        await callback.answer(_("button_removed"), show_alert=True)
        return
    await callback.answer()

    audio = _source_audio(callback)
    label = _(at.EFFECT_LABELS[effect])
    title, file_name = _file_name(audio, re.sub(r"^\W+\s*", "", label), ".mp3")
    performer = getattr(audio, "performer", None) if audio else None

    async def send(msg: Message, path: Path) -> Any:
        return await msg.answer_audio(
            audio=FSInputFile(path, filename=file_name),
            title=title,
            performer=performer,
            caption=branded(_("fx_added", effect=label), _, "audio"),
            request_timeout=_SEND_TIMEOUT,
        )

    await _run_tool(callback, _, token, lambda src: at.apply_effect(src, effect), send)


@router.callback_query(
    (F.data == "at:l")
    | F.data.startswith("at:r:")
    | F.data.startswith("at:rs:")
    | F.data.startswith("at:v:")
    | F.data.startswith("at:x:")
)
async def removed_tools(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """Lyrics / ringtone / voice / minus were removed; old buttons just say so."""
    await callback.answer(_("button_removed"), show_alert=True)


__all__ = ["router", "tools_menu", "MENU_EFFECTS"]
