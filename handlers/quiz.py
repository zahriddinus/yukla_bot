"""
handlers/quiz.py — "🎮 Qo'shiqni top" (guess the song), great for groups.

    /quiz     start a round: a 10 s voice clip + 4 answer buttons
    /quiztop  this chat's leaderboard

Rules: the first correct answer wins the round (+1 point). Everyone may
answer only once per round. After 30 s the answer is revealed. Songs come
from the bot's own media cache (songs people have downloaded), so the game
needs at least 4 of them.

Round state lives in memory (a restart simply ends running rounds);
points are stored in the quiz_scores table.
"""

from __future__ import annotations

import asyncio
import logging
import random
import uuid
from dataclasses import dataclass, field
from typing import Callable, Optional

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from database import AsyncSessionLocal, crud
from services import audio_tools as at
from services.cleanup import FileLease
from services.signature import branded
from services.task_manager import spawn
from utils.telegram import safe_edit, safe_send
from utils.text import display_name

logger = logging.getLogger(__name__)

router: Router = Router(name="quiz")

ROUND_SECONDS = 30
SNIPPET_SECONDS = 10
OPTIONS = 4


@dataclass
class Round:
    chat_id: int
    options: list[str]
    correct: int
    answer_name: str
    message: Optional[Message] = None
    answered: set[int] = field(default_factory=set)
    done: bool = False


_rounds: dict[str, Round] = {}         # round id -> state
_active_chat: dict[int, str] = {}      # chat id -> running round id
_starting: set[int] = set()            # chats preparing a round right now


def _next_keyboard(_: Callable[..., str]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=_("quiz_next_btn"), callback_data="qz:next"),
        InlineKeyboardButton(text=_("quiz_top_btn"), callback_data="qz:top"),
    ]])


async def _pick_question() -> Optional[tuple[int, list[str], int]]:
    """(media_cache id of the answer, 4 option names, index of the correct one)."""
    async with AsyncSessionLocal() as session:
        pool = await crud.random_cached_audio(session, limit=60)
    names: dict[str, int] = {}
    for row in pool:
        name = display_name(row.caption or "")
        if name and name.lower() not in {n.lower() for n in names}:
            names[name] = row.id
        if len(names) >= OPTIONS:
            break
    if len(names) < OPTIONS:
        return None
    options = list(names)
    correct = random.randrange(OPTIONS)
    return names[options[correct]], options, correct


async def start_round(message: Message, _: Callable[..., str]) -> None:
    """Prepare and post one round in the message's chat."""
    chat_id = message.chat.id
    if chat_id in _active_chat or chat_id in _starting:
        await safe_send(message, _("quiz_already_running"))
        return
    _starting.add(chat_id)
    clip = None
    try:
        status = await safe_send(message, _("quiz_preparing"))
        question = None
        for _attempt in range(3):  # a cached file_id may be gone — retry
            question = await _pick_question()
            if question is None:
                break
            cache_id, options, correct = question
            source = await at.resolve_audio(at.cached_token(cache_id), message.bot)
            if source is None:
                continue
            with FileLease([source]):
                clip = await at.make_snippet(source, SNIPPET_SECONDS)
            if clip is not None:
                break
        if question is None or clip is None:
            text = _("quiz_not_enough") if question is None else _("error_generic")
            if status is None or not await safe_edit(status, text):
                await safe_send(message, text)
            return

        round_id = uuid.uuid4().hex[:10]
        state = Round(chat_id=chat_id, options=options, correct=correct, answer_name=options[correct])
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=opt[:60], callback_data=f"qz:a:{round_id}:{i}")]
            for i, opt in enumerate(options)
        ])
        with FileLease([clip]):
            state.message = await message.answer_voice(
                voice=FSInputFile(clip, filename="quiz.ogg"),
                caption=branded(_("quiz_question", seconds=ROUND_SECONDS), _, "audio"),
                reply_markup=keyboard,
            )
        if status is not None:
            try:
                await status.delete()
            except Exception:  # noqa: BLE001
                pass
        _rounds[round_id] = state
        _active_chat[chat_id] = round_id
        spawn(_timeout(round_id, _))
    except Exception:  # noqa: BLE001
        logger.exception("Quiz round failed in chat %s", chat_id)
        await safe_send(message, _("error_generic"))
    finally:
        _starting.discard(chat_id)
        if clip is not None:
            clip.unlink(missing_ok=True)


async def _finish_round(round_id: str, caption: str, _: Callable[..., str]) -> None:
    state = _rounds.pop(round_id, None)
    if state is None:
        return
    state.done = True
    if _active_chat.get(state.chat_id) == round_id:
        _active_chat.pop(state.chat_id, None)
    if state.message is not None:
        try:
            await state.message.edit_caption(caption=caption, reply_markup=_next_keyboard(_))
        except Exception:  # noqa: BLE001 - message gone / not modified
            await safe_send(state.message, caption, reply_markup=_next_keyboard(_))


async def _timeout(round_id: str, _: Callable[..., str]) -> None:
    await asyncio.sleep(ROUND_SECONDS)
    state = _rounds.get(round_id)
    if state is not None and not state.done:
        await _finish_round(round_id, _("quiz_timeout", answer=state.answer_name), _)


@router.message(Command("quiz"))
async def cmd_quiz(message: Message, _: Callable[..., str]) -> None:
    spawn(start_round(message, _))


@router.callback_query(F.data == "qz:next")
async def cb_next(callback: CallbackQuery, _: Callable[..., str]) -> None:
    await callback.answer()
    if callback.message is not None:
        spawn(start_round(callback.message, _))


@router.callback_query(F.data.startswith("qz:a:"))
async def cb_answer(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """Check an answer; the first correct one wins."""
    try:
        _p, _a, round_id, idx = (callback.data or "").split(":")
        choice = int(idx)
    except ValueError:
        await callback.answer()
        return
    state = _rounds.get(round_id)
    if state is None or state.done:
        await callback.answer(_("quiz_round_over"), show_alert=True)
        return
    user = callback.from_user
    if user.id in state.answered:
        await callback.answer(_("quiz_already_answered"), show_alert=True)
        return
    state.answered.add(user.id)

    if choice != state.correct:
        await callback.answer(_("quiz_wrong"), show_alert=True)
        return

    state.done = True  # claim the win before any await (no double winners)
    name = user.full_name or (f"@{user.username}" if user.username else str(user.id))
    try:
        async with AsyncSessionLocal() as session:
            points = await crud.add_quiz_point(session, state.chat_id, user.id, name)
    except Exception:  # noqa: BLE001
        logger.exception("Quiz score save failed")
        points = 0
    await callback.answer(_("quiz_correct_toast"))
    await _finish_round(
        round_id,
        _("quiz_winner", name=name, answer=state.answer_name, points=points),
        _,
    )


async def _send_leaderboard(message: Message, _: Callable[..., str]) -> None:
    async with AsyncSessionLocal() as session:
        rows = await crud.quiz_leaderboard(session, message.chat.id)
    if not rows:
        await safe_send(message, _("quiz_top_empty"))
        return
    medals = ["🥇", "🥈", "🥉"]
    lines = [_("quiz_top_title"), ""]
    for i, row in enumerate(rows):
        lines.append(f"{medals[i] if i < 3 else f'{i + 1}.'} {row.name} — {row.points}")
    await safe_send(message, "\n".join(lines))


@router.message(Command("quiztop"))
async def cmd_quiztop(message: Message, _: Callable[..., str]) -> None:
    await _send_leaderboard(message, _)


@router.callback_query(F.data == "qz:top")
async def cb_top(callback: CallbackQuery, _: Callable[..., str]) -> None:
    await callback.answer()
    if callback.message is not None:
        await _send_leaderboard(callback.message, _)


__all__ = ["router", "start_round"]
