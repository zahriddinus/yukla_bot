"""
utils/telegram.py — safe wrappers around Telegram message edit / delete.

Editing or deleting a message can fail for reasons that are completely
normal in a busy bot:

  * the message was already deleted by the user (or by another task);
  * the message content is identical, so Telegram replies
    "message is not modified";
  * the chat / bot was blocked by the user (TelegramForbiddenError);
  * the message is too old to be edited (TelegramBadRequest).

Calling `message.edit_text(...)` / `message.delete()` directly therefore
raises and can abort the rest of a handler (this caused the "message to edit
/ delete not found" errors in the logs). The helpers below swallow those
expected failures and simply report success as a boolean, so callers can
always keep going.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
)
from aiogram.types import CallbackQuery, Message

logger = logging.getLogger(__name__)

# Exceptions that mean "this edit/delete cannot work — stop, do not crash".
# TelegramNotFound (404) is raised when the message was already deleted and is
# NOT a subclass of TelegramBadRequest, so it must be listed explicitly.
_SAFE_ERRORS = (TelegramBadRequest, TelegramNotFound, TelegramForbiddenError)

__all__ = [
    "safe_answer",
    "safe_edit",
    "safe_delete",
    "safe_edit_reply_markup",
    "safe_send",
    "user_id_of",
    "user_id_of_callback",
    "send_processing_message",
    "IgnoreStaleCallbackAnswer",
]

# (The old loading.webp sticker asset was removed; a text/emoji status is used.)
PROCESSING_TEXT = "⏳"


async def send_processing_message(message: Message) -> Optional[Message]:
    """
    Send a minimal "⏳" text message as the processing indicator.
    Returned so the caller can edit or delete it when the work is done.
    A text message can be edited later (unlike a sticker), which lets the
    callers show progress or errors in the same chat bubble.

    Falls back to None on failure.
    """
    return await safe_send(message, PROCESSING_TEXT)


async def safe_answer(
    callback: CallbackQuery, text: Optional[str] = None, **kwargs: Any
) -> bool:
    """
    Answer a callback query, swallowing the expected Telegram errors.

    A callback query can only be answered ONCE — Telegram silently drops any
    further answers, losing `show_alert=True` notifications. Each code path
    must therefore call this exactly once (it is safe to call with the
    localized alert text, or with no text for a plain acknowledgement).

    Args:
        callback: the callback query to answer.
        text: optional toast/alert text.
        **kwargs: forwarded to `CallbackQuery.answer` (e.g. show_alert=True).

    Returns:
        True when the answer was accepted, False otherwise.
    """
    if callback is None:
        return False
    try:
        await callback.answer(text, **kwargs)
        return True
    except _SAFE_ERRORS as exc:
        logger.debug("safe_answer skipped: %s", exc)
        return False
    except Exception:  # noqa: BLE001
        logger.debug("safe_answer unexpected failure", exc_info=True)
        return False


async def safe_edit(message: Message, text: str, **kwargs: Any) -> bool:
    """
    Edit a message's text, swallowing the expected Telegram errors.

    Args:
        message: the message to edit.
        text: the new text.
        **kwargs: forwarded to `Message.edit_text` (e.g. reply_markup,
            parse_mode, disable_web_page_preview).

    Returns:
        True when the edit succeeded, False otherwise.
    """
    if message is None:
        return False
    try:
        await message.edit_text(text, **kwargs)
        return True
    except _SAFE_ERRORS as exc:
        # "message is not modified" / "message to edit not found" / blocked.
        logger.debug("safe_edit skipped: %s", exc)
        return False
    except Exception:  # noqa: BLE001 - never let a cosmetic edit crash a flow
        logger.debug("safe_edit unexpected failure", exc_info=True)
        return False


async def safe_edit_reply_markup(
    message: Message, reply_markup: Any = None
) -> bool:
    """
    Edit only a message's reply markup, swallowing expected errors.

    Returns True on success, False otherwise.
    """
    if message is None:
        return False
    try:
        await message.edit_reply_markup(reply_markup=reply_markup)
        return True
    except _SAFE_ERRORS as exc:
        logger.debug("safe_edit_reply_markup skipped: %s", exc)
        return False
    except Exception:  # noqa: BLE001
        logger.debug("safe_edit_reply_markup unexpected failure", exc_info=True)
        return False


async def safe_delete(message: Message) -> bool:
    """
    Delete a message, swallowing the expected Telegram errors.

    Returns True when the message was deleted, False otherwise (already gone,
    too old, or the bot was blocked).
    """
    if message is None:
        return False
    try:
        await message.delete()
        return True
    except _SAFE_ERRORS as exc:
        logger.debug("safe_delete skipped: %s", exc)
        return False
    except Exception:  # noqa: BLE001
        logger.debug("safe_delete unexpected failure", exc_info=True)
        return False


async def safe_send(message: Message, text: str, **kwargs: Any) -> Optional[Message]:
    """
    Send a fresh message, swallowing the expected Telegram errors.

    Unlike `Message.answer`, this never crashes the caller when the chat is
    unaccessible (user blocked the bot, chat deleted, etc.) — a common case
    for background-task error messages.

    Args:
        message: message used to reply (source chat).
        text: the text to send.
        **kwargs: forwarded to `Message.answer`.

    Returns:
        The sent Message on success, None otherwise.
    """
    if message is None:
        return None
    try:
        return await message.answer(text, **kwargs)
    except _SAFE_ERRORS as exc:
        logger.debug("safe_send skipped: %s", exc)
        return None
    except Exception:  # noqa: BLE001
        logger.debug("safe_send unexpected failure", exc_info=True)
        return None


def user_id_of(message: Message) -> int:
    """Return the sender's user id, or 0 for channel posts / anonymous."""
    return message.from_user.id if message.from_user else 0


def user_id_of_callback(callback: CallbackQuery) -> int:
    """Return the callback sender's user id, or 0 if unavailable."""
    return callback.from_user.id if callback.from_user else 0


# --------------------------------------------------------------------------- #
# Request middleware: stale callback answers must never abort a handler
# --------------------------------------------------------------------------- #
from aiogram.client.session.middlewares.base import BaseRequestMiddleware  # noqa: E402
from aiogram.methods import AnswerCallbackQuery  # noqa: E402

_STALE_CALLBACK_MARKERS = ("query is too old", "query id is invalid")


class IgnoreStaleCallbackAnswer(BaseRequestMiddleware):
    """
    Swallow "query is too old" errors from answerCallbackQuery.

    Telegram only accepts an answer within ~15 s of the button press. After a
    restart or a slow moment the bot receives queued taps whose answer window
    has passed; `await callback.answer()` then raises and aborted the REST of
    the handler (e.g. the effects menu was never shown). Answering is only a
    UI nicety, so failing to answer is logged and treated as success.
    """

    async def __call__(self, make_request, bot, method):  # noqa: ANN001
        try:
            return await make_request(bot, method)
        except TelegramBadRequest as exc:
            if isinstance(method, AnswerCallbackQuery) and any(
                marker in str(exc).lower() for marker in _STALE_CALLBACK_MARKERS
            ):
                logger.debug("Ignored stale callback answer: %s", exc)
                return True
            raise
