"""
handlers/menu_commands.py — extra "/" menu commands.

Implements the commands registered in the Telegram command menu:

    /my       — the user's saved playlist (empty for now)
    /playlist — explanation of the playlist feature
    /round    — convert a video to a round Telegram video note (FSM flow)
    /top      — most-downloaded songs of the last 7 days (from the DB)
    /new      — songs most recently added to the bot (from the DB)
    /cancel   — cancel the /round flow (clears the FSM state)

`/settings` and `/help` already exist (handlers/settings.py and
handlers/start.py) and are intentionally not duplicated here.

The round-video conversion reuses the ffmpeg helpers from
handlers/effects.py and downloads the source from Telegram itself.
"""

from __future__ import annotations

import logging
import uuid
from pathlib import Path
from urllib.parse import urlencode
from typing import Callable

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from config import settings
from database import AsyncSessionLocal
from database import crud
from services.task_manager import spawn
from utils.telegram import (
    safe_delete,
    safe_edit_reply_markup,
    send_processing_message,
    user_id_of,
)
from utils.text import display_name

logger = logging.getLogger(__name__)

router: Router = Router(name="menu_commands")


class RoundFlow(StatesGroup):
    """FSM states used by the /round video-conversion flow."""

    waiting_video: State = State()


# --------------------------------------------------------------------------- #
# /my — saved playlist (play / share / import)
# --------------------------------------------------------------------------- #
_PLAYLIST_SHOWN = 30  # songs listed (and given play buttons) per message


def _playlist_text(songs: list, _: Callable[..., str], title: str) -> str:
    lines = [title]
    for index, song in enumerate(songs[:_PLAYLIST_SHOWN], start=1):
        name = song.title or _("unknown_title")
        artist = song.artist or ""
        entry = f"{index}. {name}"
        if artist and artist.lower() not in name.lower():
            entry += f" — {artist}"
        lines.append(entry)
    if len(songs) > _PLAYLIST_SHOWN:
        lines.append(f"… +{len(songs) - _PLAYLIST_SHOWN}")
    return "\n".join(lines)


def _play_buttons(songs: list) -> list[list[InlineKeyboardButton]]:
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for index, song in enumerate(songs[:_PLAYLIST_SHOWN], start=1):
        row.append(InlineKeyboardButton(text=str(index), callback_data=f"my:p:{song.id}"))
        if len(row) == 6:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return rows


@router.message(Command("my"))
async def cmd_my(message: Message, _: Callable[..., str]) -> None:
    """Show the user's playlist with play buttons and a share button."""
    user_id = user_id_of(message)
    try:
        async with AsyncSessionLocal() as session:
            songs = list(await crud.get_saved_songs(session, user_id, limit=100))
    except Exception:  # noqa: BLE001
        logger.exception("Failed to load playlist")
        await message.answer(_("error_generic"))
        return

    if not songs:
        await message.answer(_("my_empty"))
        return

    rows = _play_buttons(songs)
    rows.append([InlineKeyboardButton(text=_("playlist_share_btn"), callback_data="my:share")])
    await message.answer(
        _playlist_text(songs, _, _("my_title", count=len(songs))) + "\n\n" + _("playlist_play_hint"),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(F.data.startswith("my:p:"))
async def cb_play_song(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """Download a playlist song: its YouTube link, else the top search hit."""
    await callback.answer()
    try:
        song_id = int((callback.data or "").split(":")[2])
    except (IndexError, ValueError):
        return
    if callback.message is None:
        return
    async with AsyncSessionLocal() as session:
        song = await crud.get_saved_song(session, song_id)
    if song is None:
        await callback.message.answer(_("link_expired"))
        return

    message = callback.message
    user_id = callback.from_user.id
    name = f"{song.artist} - {song.title}".strip(" -") if song.artist else song.title

    async def job() -> None:
        from handlers.download import _schedule_download
        from handlers.search import SearchFailed, search_songs

        url = song.youtube_url
        if not url:
            try:
                hits = await search_songs(name, limit=3)
            except SearchFailed:
                hits = []
            if not hits:
                await message.answer(_("search_nothing"))
                return
            url = hits[0]["url"]
        status = await send_processing_message(message)
        _schedule_download(
            message, _, url, "youtube", as_audio=True, status=status,
            title_hint=name, user_id=user_id,
        )

    spawn(job())


@router.callback_query(F.data == "my:share")
async def cb_share_playlist(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """Give the user a link to their playlist (+ a Telegram share button)."""
    await callback.answer()
    if callback.message is None:
        return
    async with AsyncSessionLocal() as session:
        code = await crud.get_or_create_share_code(session, callback.from_user.id)
    link = f"https://t.me/{(settings.bot_username or '').lstrip('@')}?start=pl_{code}"
    share_url = "https://t.me/share/url?" + urlencode({"url": link, "text": _("playlist_share_text")})
    await callback.message.answer(
        _("playlist_share_link", link=link),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=_("playlist_share_send"), url=share_url)
        ]]),
        disable_web_page_preview=True,
    )


async def open_shared_playlist(message: Message, _: Callable[..., str], code: str) -> None:
    """Show someone else's shared playlist (deep link pl_<code>)."""
    async with AsyncSessionLocal() as session:
        owner = await crud.get_share_owner(session, code)
        songs = list(await crud.get_saved_songs(session, owner, limit=100)) if owner else []
    if not songs:
        await message.answer(_("playlist_shared_missing"))
        return
    rows = _play_buttons(songs)
    rows.append([InlineKeyboardButton(text=_("playlist_import_btn"), callback_data=f"my:imp:{code}")])
    await message.answer(
        _playlist_text(songs, _, _("playlist_shared_title", count=len(songs))),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(F.data.startswith("my:imp:"))
async def cb_import_playlist(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """Copy a shared playlist into the user's own playlist."""
    code = (callback.data or "").split(":", 2)[2]
    async with AsyncSessionLocal() as session:
        owner = await crud.get_share_owner(session, code)
        if owner is None:
            await callback.answer(_("playlist_shared_missing"), show_alert=True)
            return
        songs = await crud.get_saved_songs(session, owner, limit=100)
        added = await crud.import_songs(session, callback.from_user.id, songs)
        total = await crud.count_saved_songs(session, callback.from_user.id)
    await callback.answer(_("playlist_imported", added=added, total=total), show_alert=True)


# --------------------------------------------------------------------------- #
# /playlist — feature explanation
# --------------------------------------------------------------------------- #
@router.message(Command("playlist"))
async def cmd_playlist(message: Message, _: Callable[..., str]) -> None:
    """Explain how the playlist feature works."""
    await message.answer(_("playlist_info"))


# --------------------------------------------------------------------------- #
# /round — convert a video to a round video note
# --------------------------------------------------------------------------- #
@router.message(Command("round"))
async def cmd_round(
    message: Message,
    state: FSMContext,
    _: Callable[..., str],
) -> None:
    """
    Start the /round flow.

    * If the command is a reply to a video, convert that video immediately.
    * If it is a reply to something that is not a video, show usage help.
    * Otherwise switch to the waiting_video state and ask for a video.
    """
    reply = message.reply_to_message
    if reply is not None:
        await state.clear()
        if reply.video is not None:
            await _convert_to_round(
                message, reply.video.file_id, user_id_of(message), _
            )
            return
        await message.answer(_("round_help"))
        return

    await state.set_state(RoundFlow.waiting_video)
    await message.answer(_("round_enabled"))


@router.message(RoundFlow.waiting_video, F.video)
async def round_receive_video(
    message: Message,
    state: FSMContext,
    _: Callable[..., str],
) -> None:
    """Convert the video sent while the /round flow is active."""
    await state.clear()
    if message.from_user is None or message.video is None:
        return
    await _convert_to_round(message, message.video.file_id, user_id_of(message), _)


@router.message(Command("cancel"))
async def cmd_cancel(
    message: Message,
    state: FSMContext,
    _: Callable[..., str],
) -> None:
    """Cancel an active flow (e.g. /round) and confirm with the user."""
    await state.clear()
    await message.answer(_("cancel"))


async def _convert_to_round(
    message: Message,
    file_id: str,
    user_id: int,
    _: Callable[..., str],
) -> None:
    """
    Download a Telegram video, crop it to a square and send it back as a
    round video note (384x384, Telegram's preferred round-video size).

    Args:
        message: message used to reply / show status.
        file_id: Telegram file id of the source video.
        user_id: owner id, used to build a unique temporary file name.
        _: i18n translator.
    """
    # Local import: avoids a circular import between handlers packages.
    from handlers.effects import _ffmpeg_exe, _run_ffmpeg

    status = await message.answer("⌛")

    source: Path | None = None
    destination: Path | None = None
    try:
        source = (
            settings.download_path
            / f"round_{user_id}_{uuid.uuid4().hex[:10]}.mp4"
        )
        file = await message.bot.get_file(file_id)
        await message.bot.download(file, destination=source)

        destination = source.with_suffix(".round.mp4")
        args = [
            _ffmpeg_exe(),
            "-y",
            "-i",
            str(source),
            "-vf",
            "crop='min(iw,ih)':'min(iw,ih)',scale=384:384",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            str(destination),
        ]
        code, error = await _run_ffmpeg(args)
        if code != 0 or not destination.exists():
            raise RuntimeError(f"round conversion failed: {error[-400:]}")

        await message.answer_video_note(
            video_note=FSInputFile(destination, filename="round.mp4")
        )
        await safe_delete(status)
    except Exception:  # noqa: BLE001 - never crash on a bad / long video
        logger.exception("Round conversion failed")
        await safe_delete(status)
        await message.answer(_("round_failed"))
    finally:
        # Always remove the temporary files (set avoids double delete).
        for temp in {source, destination}:
            if temp is None:
                continue
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                logger.debug("Could not delete %s", temp, exc_info=True)


# --------------------------------------------------------------------------- #
# /short — short URL
# --------------------------------------------------------------------------- #
@router.message(Command("short"))
async def cmd_short(message: Message, _: Callable[..., str]) -> None:
    """Shorten the URL in the command argument (or the replied message)."""
    from services.shortener import shorten_url

    text = (message.text or "").strip()
    parts = text.split(maxsplit=1)
    target = parts[1].strip() if len(parts) > 1 else ""
    if not target and message.reply_to_message is not None:
        target = (
            message.reply_to_message.text
            or message.reply_to_message.caption
            or ""
        ).strip()
    if not target or not (target.startswith("http://") or target.startswith("https://")):
        await message.answer(_("short_usage"))
        return

    short = await shorten_url(target)
    await message.answer(
        _("short_result", url=target[:200], short=short),
        disable_web_page_preview=True,
    )


# --------------------------------------------------------------------------- #
# /top and /new — charts built from the bot's own downloads
# --------------------------------------------------------------------------- #
_CHART_SIZE = 10


async def build_chart(
    _: Callable[..., str],
    title: str,
    items: list[tuple[str, str]],
    counts: list[int] | None = None,
    extra_rows: list[list[InlineKeyboardButton]] | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """
    Text + keyboard of a numbered chart. Buttons are `ch:<media_cache id>`,
    i.e. stateless: they keep working after restarts (weekly broadcast).
    """
    async with AsyncSessionLocal() as session:
        cache = await crud.get_cached_audio_map(session, [u for u, _t in items])

    lines = [title, ""]
    buttons: list[InlineKeyboardButton] = []
    for index, (url, song) in enumerate(items, start=1):
        line = f"{index}. {display_name(song) or song}"
        if counts:
            line += f"  ·  {counts[index - 1]}×"
        lines.append(line)
        row = cache.get(url)
        if row is not None:
            buttons.append(InlineKeyboardButton(text=str(index), callback_data=f"ch:{row.id}"))
    lines += ["", _("chart_pick_hint")]

    rows = [buttons[i : i + 5] for i in range(0, len(buttons), 5)]
    rows += extra_rows or []
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def _sub_button(_: Callable[..., str], subscribed: bool) -> list[InlineKeyboardButton]:
    key = "weekly_unsubscribe_btn" if subscribed else "weekly_subscribe_btn"
    return [InlineKeyboardButton(text=_(key), callback_data="ch:sub")]


@router.message(Command("top"))
async def cmd_top(message: Message, _: Callable[..., str]) -> None:
    """Most-downloaded songs of the last 7 days (+ weekly subscription toggle)."""
    try:
        async with AsyncSessionLocal() as session:
            top = await crud.top_audio(session, days=7, limit=_CHART_SIZE)
            subscribed = await crud.is_chart_subscriber(session, user_id_of(message))
    except Exception:  # noqa: BLE001
        logger.exception("Failed to build /top")
        await message.answer(_("error_generic"))
        return
    if not top:
        await message.answer(_("top_empty"), reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[_sub_button(_, subscribed)]))
        return
    text, markup = await build_chart(
        _, _("top_title_week"), [(u, t) for u, t, _n in top],
        counts=[n for _u, _t, n in top], extra_rows=[_sub_button(_, subscribed)],
    )
    await message.answer(text, reply_markup=markup, disable_web_page_preview=True)


@router.message(Command("new"))
async def cmd_new(message: Message, _: Callable[..., str]) -> None:
    """Songs most recently added to the bot."""
    try:
        async with AsyncSessionLocal() as session:
            items = await crud.newest_audio(session, limit=_CHART_SIZE)
    except Exception:  # noqa: BLE001
        logger.exception("Failed to build /new")
        await message.answer(_("error_generic"))
        return
    if not items:
        await message.answer(_("new_empty"))
        return
    text, markup = await build_chart(_, _("new_title"), items)
    await message.answer(text, reply_markup=markup, disable_web_page_preview=True)


@router.callback_query(F.data == "ch:sub")
async def cb_weekly_toggle(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """Subscribe / unsubscribe from the Monday chart."""
    async with AsyncSessionLocal() as session:
        now_on = await crud.toggle_chart_subscription(session, callback.from_user.id)
    await callback.answer(_("weekly_subscribed" if now_on else "weekly_unsubscribed"), show_alert=True)
    # Flip the button label in place (keep the rest of the keyboard).
    msg = callback.message
    if msg is not None and msg.reply_markup is not None:
        rows = [
            r for r in msg.reply_markup.inline_keyboard
            if not any(b.callback_data == "ch:sub" for b in r)
        ]
        rows.append(_sub_button(_, now_on))
        await safe_edit_reply_markup(msg, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("ch:"))
async def cb_chart_pick(callback: CallbackQuery, _: Callable[..., str]) -> None:
    """Download a chart entry as audio (from the media cache when possible)."""
    await callback.answer()
    try:
        cache_id = int((callback.data or "").split(":", 1)[1])
    except ValueError:
        return
    if callback.message is None:
        return
    async with AsyncSessionLocal() as session:
        row = await crud.get_cached_media_by_id(session, cache_id)
    if row is None:
        await callback.message.answer(_("link_expired"))
        return

    # Local import: handlers.download is heavy and imports many services.
    from handlers.download import _schedule_download

    status = await send_processing_message(callback.message)
    _schedule_download(
        callback.message, _, row.url, row.platform or "youtube",
        as_audio=True, status=status, title_hint=row.caption,
        user_id=callback.from_user.id,
    )


__all__ = ["router", "RoundFlow"]
